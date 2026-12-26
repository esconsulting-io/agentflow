"""A saved user action survives client loss and executes once through normal admission."""

import asyncio
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from agentflow_core.agent_lab.conversations import agent_lab_lane_job_id
from agentflow_core.app.endpoints import agent_lab, agent_lab_session_state
from agentflow_core.app.job_runtimes import register_app_job_runtimes
from agentflow_core.batch.job_store import get_status
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.database.migration_models import BatchJob
from agentflow_core.llm.providers import litellm_transport
from agentflow_core.workers import agent_lab_dispatch_jobs
from agentflow_core.workers.batch_worker import BatchJobWorker
from tests.fixtures.fast_child import create_fast_child
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.test_chat_turn_admission import OWNER, chat  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.prepared_catalog("OPENAI_API_KEY")]


async def drain_lane_worker(tenant):
    register_app_job_runtimes()
    worker = BatchJobWorker(tenant=tenant)
    try:
        await worker.poll()
        tasks = tuple(worker._async_job_tasks.values())
        assert tasks, "A fresh worker must discover the durable lane without the client"
        await asyncio.wait_for(asyncio.gather(*tasks), 45)
    finally:
        await worker.shutdown_background_tasks()


@pytest.fixture
async def fake_lab_provider(monkeypatch):
    from agentflow_core.budget.funder_runtime import close_funder_runtime, start_funder_runtime
    from agentflow_core.config import settings as config_settings
    from agentflow_core.utils import redis_pool

    redis_url = os.environ["PROVIDER_ACCOUNTING_TEST_REDIS_URL"]
    monkeypatch.setattr(config_settings.settings, "REDIS_URL", redis_url)
    monkeypatch.setattr("agentflow_core.llm.counter_redis.REDIS_URL", redis_url)
    redis_pool.reset_shared_redis()
    await close_funder_runtime()
    await start_funder_runtime()
    calls = []

    async def provider(**kwargs):
        calls.append(kwargs)

        async def chunks():
            response = SimpleNamespace(
                id=f"resp_{uuid4().hex}",
                status="completed",
                output=[],
                usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15),
            )
            yield SimpleNamespace(type="response.created", response=response)
            yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Durable answer.")
            yield SimpleNamespace(type="response.completed", response=response)

        return chunks()

    monkeypatch.setattr(litellm_transport.litellm, "aresponses", provider)
    try:
        yield calls
    finally:
        await close_funder_runtime()


@pytest.mark.parametrize("kind", ["agent", "sub_agent"])
async def test_prompt_retry_and_cold_worker_recovery_use_recorded_configuration_once(chat, fake_lab_provider, kind):  # noqa: F811
    from agentflow_core.database.migration_models import AgentSubagents
    from agentflow_core.models.agent_models import AgentConfig

    tenant = get_current_tenant()
    principal = authenticated_principal_fixture(user_id=OWNER, tenant_name=tenant, token_scopes=("agentflow:admin",))
    _, parent_id, _ = chat
    agent_id = parent_id
    db = await get_database()
    if kind == "sub_agent":
        child = await AgentCatalogStore(db).create_agent(
            AgentConfig(
                id=f"lab_child_{uuid4().hex}",
                name=f"LabChild{uuid4().hex}",
                is_system_agent=False,
                llm_config={"model": "openai/gpt-5.4"},
            )
        )
        agent_id = child.id
        async with db.async_session_factory() as session, session.begin():
            session.add(AgentSubagents(parent_id=parent_id, child_id=agent_id))
    calls = fake_lab_provider
    saved = await agent_lab.create_agent_lab_session(
        agent_lab_session_state.AgentLabCreateSessionRequest(candidate_ids=[agent_id], title="Durable comparison"),
        principal,
    )
    await agent_lab.update_agent_lab_candidate_overrides(
        agent_lab.AgentLabUpdateCandidateOverridesRequest(
            runtime_overrides={
                "model": "openai/gpt-5.4",
                "max_tokens": 1234,
            }
        ),
        None,
        saved.id,
        saved.candidates[0].id,
        principal,
    )
    request = agent_lab_session_state.AgentLabCreateMessageRequest(
        message="Answer the saved comparison.", request_id=str(uuid4())
    )
    first = await agent_lab.create_agent_lab_message(request, saved.id, principal)
    duplicate = await agent_lab.create_agent_lab_message(request, saved.id, principal)
    assert first.message.id == duplicate.message.id
    assert first.message.request_id == duplicate.message.request_id == request.request_id
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as conflict:
        await agent_lab.create_agent_lab_message(
            request.model_copy(update={"message": "A different prompt under the same request ID"}), saved.id, principal
        )
    assert conflict.value.status_code == 409
    response = first.message.responses[0]
    candidate = saved.candidates[0]
    job_id = agent_lab_lane_job_id(candidate.conversation_id, response.message_id)
    queued = await get_status(job_id)
    assert queued is not None, "The accepted prompt must commit its durable dispatch intent"
    assert queued["status"] == "queued"
    assert calls == []  # The durable HTTP write never invokes a provider.
    projected = await agent_lab.get_agent_lab_session(saved.id, principal)
    assert projected.messages[0].responses[0].status == "queued"
    assert projected.messages[0].request_id == request.request_id
    db = await get_database()
    async with db.async_session_factory() as session:
        jobs = list(await session.scalars(select(BatchJob).where(BatchJob.id == job_id)))
        assert len(jobs) == 1
        assert "token_claims" in jobs[0].job_metadata["config"]["principal"]
        assert jobs[0].job_metadata["config"]["principal"]["token_claims"] == {}

    await agent_lab.update_agent_lab_candidate_overrides(
        agent_lab.AgentLabUpdateCandidateOverridesRequest(runtime_overrides={"max_tokens": 777}),
        None,
        saved.id,
        saved.candidates[0].id,
        principal,
    )
    # Client is gone; a newly constructed process worker discovers and executes it.
    await drain_lane_worker(tenant)
    status = await get_status(job_id)
    assert status["status"] == "completed", status["error"]
    runs = await ConversationService.list_runs(candidate.conversation_id, message_id=response.message_id)
    assert len(runs) == 1
    assert runs[0].status == "completed", runs[0].error_info
    assert len(calls) == 1
    assert calls[0]["max_output_tokens"] == 1234
    await drain_lane_worker_after_requeue(tenant, job_id)
    assert len(calls) == 1  # A stale delivery replays the accepted run, never pays twice.
    retried = await agent_lab.retry_agent_lab_message_response(
        agent_lab.AgentLabRetryMessageResponseRequest(expected_message_id=response.message_id),
        saved.id,
        first.message.id,
        candidate.id,
        principal,
    )
    retry_id = retried.response.message_id
    assert retry_id != response.message_id
    assert (await get_status(agent_lab_lane_job_id(candidate.conversation_id, retry_id)))["status"] == "queued"
    await drain_lane_worker(tenant)
    assert len(calls) == 2
    assert len(await ConversationService.list_runs(candidate.conversation_id, message_id=retry_id)) == 1


async def drain_lane_worker_after_requeue(tenant, job_id):
    # Simulate recovery of an at-least-once delivery after the normal run committed.
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            text("UPDATE batch_jobs SET status='queued', completed_at=NULL WHERE id=:id"), {"id": job_id}
        )
    await drain_lane_worker(tenant)


async def test_queue_rollback_and_revoked_editor_authority_never_dispatch(chat, fake_lab_provider, monkeypatch):  # noqa: F811
    from fastapi import HTTPException
    from sqlalchemy import func

    from agentflow_core.database.migration_models import ConversationPart

    tenant = get_current_tenant()
    owner = authenticated_principal_fixture(user_id=OWNER, tenant_name=tenant)
    editor = authenticated_principal_fixture(user_id="lab-editor", tenant_name=tenant)
    _, agent_id, _ = chat
    saved = await agent_lab.create_agent_lab_session(
        agent_lab_session_state.AgentLabCreateSessionRequest(candidate_ids=[agent_id], title="Accepted authority"),
        owner,
    )
    parent_grant = (
        await ConversationService.upsert_grant(
            conversation_id=saved.id,
            grantee_type="user",
            grantee_id=editor.user_id,
            access_level="editor",
            grant_source="direct_share",
            granted_by_user_id=owner.user_id,
        )
    ).id
    real_enqueue = agent_lab.enqueue_lane_in_session

    async def fail_after_queue(*args, **kwargs):
        await real_enqueue(*args, **kwargs)
        raise RuntimeError("Queue publication fixture failure")

    request = agent_lab_session_state.AgentLabCreateMessageRequest(
        message="Only the accepted prompt.", request_id=str(uuid4())
    )
    with monkeypatch.context() as patch:
        patch.setattr(agent_lab, "enqueue_lane_in_session", fail_after_queue)
        with pytest.raises(RuntimeError, match="Queue publication fixture failure"):
            await agent_lab.create_agent_lab_message(request, saved.id, editor)
    db = await get_database()
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(ConversationPart).where(ConversationPart.conversation_id == saved.id)
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(BatchJob)
                .where(BatchJob.job_metadata["config"]["session_id"].as_string() == saved.id)
            )
            == 0
        )
    accepted = await agent_lab.create_agent_lab_message(request, saved.id, editor)
    assert fake_lab_provider == []
    assert await ConversationService.revoke_grant(saved.id, parent_grant)
    await drain_lane_worker(tenant)
    response = accepted.message.responses[0]
    job = await get_status(agent_lab_lane_job_id(saved.candidates[0].conversation_id, response.message_id))
    assert job["status"] == "failed"
    assert fake_lab_provider == []
    assert (
        await ConversationService.list_runs(saved.candidates[0].conversation_id, message_id=response.message_id) == []
    )
    current = await agent_lab.get_agent_lab_session(saved.id, owner)
    assert current.messages[0].responses[0].status == "failed"
    with pytest.raises(HTTPException) as error:
        await agent_lab.start_agent_lab_message_response(
            agent_lab.AgentLabRetryMessageResponseRequest(expected_message_id=response.message_id),
            saved.id,
            accepted.message.id,
            saved.candidates[0].id,
            editor,
        )
    assert error.value.status_code == 404

    # Capacity is admission, not a partially accepted prompt: roll back the first lane if the second cannot claim.
    from fastapi import BackgroundTasks

    from agentflow_core.models.agent_models import AgentConfig
    from agentflow_core.workers.batch_capacity import BatchJobBackgroundCapacity

    other = await AgentCatalogStore(db).create_agent(
        AgentConfig(id=f"capacity_{uuid4().hex}", name=f"Capacity{uuid4().hex}", is_system_agent=False)
    )
    comparison = await agent_lab.create_agent_lab_session(
        agent_lab_session_state.AgentLabCreateSessionRequest(
            candidate_ids=[agent_id, other.id], title="Atomic capacity"
        ),
        owner,
    )
    capacity = BatchJobBackgroundCapacity(1)
    with monkeypatch.context() as patch:
        patch.setattr(agent_lab_dispatch_jobs, "get_batch_job_background_capacity", lambda: capacity)
        with pytest.raises(HTTPException) as full:
            await agent_lab.create_agent_lab_message(
                agent_lab_session_state.AgentLabCreateMessageRequest(
                    message="Both lanes or neither", request_id=str(uuid4())
                ),
                comparison.id,
                owner,
                background_tasks=BackgroundTasks(),
            )
    assert full.value.status_code == 429
    assert capacity.active_count == 0
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(ConversationPart)
                .where(ConversationPart.conversation_id == comparison.id)
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(BatchJob)
                .where(BatchJob.job_metadata["config"]["session_id"].as_string() == comparison.id)
            )
            == 0
        )
    assert fake_lab_provider == []


async def test_session_editor_prompt_runs_owner_lane_with_overrides_fixed_at_acceptance(chat, fake_lab_provider):  # noqa: F811
    from agentflow_core.database.migration_models import ConversationGrant

    tenant = get_current_tenant()
    owner = authenticated_principal_fixture(user_id=OWNER, tenant_name=tenant, token_scopes=("agentflow:admin",))
    editor = authenticated_principal_fixture(user_id="lab-prompt-editor", tenant_name=tenant)
    _, agent_id, _ = chat
    saved = await agent_lab.create_agent_lab_session(
        agent_lab_session_state.AgentLabCreateSessionRequest(candidate_ids=[agent_id], title="Shared prompt"), owner
    )
    candidate = saved.candidates[0]
    # The editor is granted the session only; its candidate conversation stays the owner's.
    await ConversationService.upsert_grant(
        conversation_id=saved.id,
        grantee_type="user",
        grantee_id=editor.user_id,
        access_level="editor",
        grant_source="direct_share",
        granted_by_user_id=owner.user_id,
    )
    accepted = await agent_lab.create_agent_lab_message(
        agent_lab_session_state.AgentLabCreateMessageRequest(
            message="Answer for the shared session.", request_id=str(uuid4())
        ),
        saved.id,
        editor,
    )
    response = accepted.message.responses[0]
    assert response.runtime_overrides is not None
    assert response.runtime_overrides.model_dump(exclude_none=True) == {}
    # An edit after acceptance governs later runs; the queued lane keeps the configuration it accepted.
    await agent_lab.update_agent_lab_candidate_overrides(
        agent_lab.AgentLabUpdateCandidateOverridesRequest(runtime_overrides={"max_tokens": 777}),
        None,
        saved.id,
        candidate.id,
        owner,
    )
    await drain_lane_worker(tenant)
    job = await get_status(agent_lab_lane_job_id(candidate.conversation_id, response.message_id))
    assert job["status"] == "completed", job["error"]
    runs = await ConversationService.list_runs(candidate.conversation_id, message_id=response.message_id)
    assert [run.status for run in runs] == ["completed"]
    assert len(fake_lab_provider) == 1
    assert fake_lab_provider[0].get("max_output_tokens") != 777
    db = await get_database()
    async with db.async_session_factory() as session:
        grants = list(
            await session.scalars(
                select(ConversationGrant).where(
                    ConversationGrant.conversation_id == candidate.conversation_id,
                    ConversationGrant.revoked_at.is_(None),
                )
            )
        )
    assert {(g.grantee_id, g.access_level, g.grant_source) for g in grants} == {
        (owner.user_id, "owner", "owner"),
        (editor.user_id, "editor", "agent_lab_lane"),
    }


async def test_shared_editor_approval_atomically_queues_with_parent_ownership(chat, fake_lab_provider, monkeypatch):  # noqa: F811
    from agentflow_core.batch import job_store
    from agentflow_core.database.migration_models import Conversation, ConversationGrant

    tenant = get_current_tenant()
    owner = authenticated_principal_fixture(user_id=OWNER, tenant_name=tenant)
    editor = authenticated_principal_fixture(
        user_id="approving-editor", tenant_name=tenant, token_scopes=("agentflow:admin",)
    )
    _, agent_id, _ = chat
    saved = await agent_lab.create_agent_lab_session(
        agent_lab_session_state.AgentLabCreateSessionRequest(candidate_ids=[agent_id], title="Shared recommendation"),
        owner,
    )
    await ConversationService.upsert_grant(
        conversation_id=saved.id,
        grantee_type="user",
        grantee_id=editor.user_id,
        access_level="editor",
        grant_source="direct_share",
        granted_by_user_id=owner.user_id,
    )
    summary_id = f"seed_{uuid4().hex}"
    observed = {
        "candidate_id": saved.candidates[0].id,
        "message_id": f"original_{uuid4().hex}",
        "observed": True,
        "content": "The original answer",
    }
    await SystemEventStore.add_system_event_part(
        conversation_id=saved.id,
        part_id=summary_id,
        content="Compare an approved response.",
        extra_metadata={"agent_lab_event": "message", "message_id": summary_id, "responses": [observed]},
    )
    parent = await ConversationService.get_conversation(saved.id)
    proposal = agent_lab_session_state.AgentLabProposal.model_validate(
        {
            "id": "proposal",
            "title": "Bounded answer",
            "hypothesis": "A shorter token budget can improve focus.",
            "changes": [{"path": "max_tokens", "operation": "set", "value": 1234, "rationale": "Bound the response"}],
            "effective_config": {"runtime_overrides": {"max_tokens": 1234}},
            "expected_tradeoffs": "Less detail",
        }
    )
    await ConversationService.update_conversation(
        saved.id,
        metadata={
            "agent_lab": {
                **parent.metadata["agent_lab"],
                "source_seed": {
                    "source_conversation_id": saved.id,
                    "source_user_part_id": summary_id,
                    "source_assistant_part_id": observed["message_id"],
                    "source_agent_id": agent_id,
                },
                "auto": agent_lab.AgentLabAutoState(
                    proposals=[agent_lab.AgentLabStoredProposal(proposal=proposal)]
                ).model_dump(),
            }
        },
    )
    seeded = await ConversationService.get_conversation(saved.id)
    valid_payload = seeded.metadata["agent_lab"]
    approval = agent_lab.AgentLabProposalApprovalRequest(revision=0)
    for retained_seed in ("absent", None, {}):
        invalid_payload = {**valid_payload}
        if retained_seed == "absent":
            del invalid_payload["source_seed"]
            expected_error = "This recommendation has no source response; create a seeded Lab session"
        else:
            invalid_payload["source_seed"] = retained_seed
            expected_error = "The retained source response is invalid; create a new seeded Lab session"
        await ConversationService.update_conversation(saved.id, metadata={"agent_lab": invalid_payload})
        with pytest.raises(agent_lab.HTTPException) as invalid:
            await agent_lab.approve_agent_lab_recommendation(None, approval, saved.id, "proposal", editor)
        assert invalid.value.status_code == 409 and invalid.value.detail == expected_error
        retained = await ConversationService.get_conversation(saved.id)
        assert len(retained.metadata["agent_lab"]["candidates"]) == 1
        assert retained.metadata["agent_lab"]["auto"]["proposals"][0]["status"] == "recommended"
    await ConversationService.update_conversation(saved.id, metadata={"agent_lab": valid_payload})
    with pytest.raises(agent_lab.HTTPException) as stale:
        await agent_lab.approve_agent_lab_recommendation(
            None, agent_lab.AgentLabProposalApprovalRequest(revision=1), saved.id, "proposal", editor
        )
    assert stale.value.status_code == 409 and stale.value.detail == "This recommendation changed; reload and try again"
    real_create = job_store.create_job_in_session

    async def fail_after_job(*args, **kwargs):
        await real_create(*args, **kwargs)
        raise RuntimeError("Approval queue fixture failure")

    with monkeypatch.context() as patch:
        patch.setattr(job_store, "create_job_in_session", fail_after_job)
        with pytest.raises(RuntimeError, match="Approval queue fixture failure"):
            await agent_lab.approve_agent_lab_recommendation(None, approval, saved.id, "proposal", editor)
    current = await agent_lab.get_agent_lab_session(saved.id, owner)
    assert len(current.candidates) == 1
    assert len(current.messages[0].responses) == 1
    assert current.auto.proposals[0].status == "recommended"
    real_commit = agent_lab_dispatch_jobs.commit_agent_lab_recommendation_approval
    both_ready = asyncio.Event()
    ready = 0

    async def simultaneous_approval(**kwargs):
        nonlocal ready
        ready += 1
        if ready == 2:
            both_ready.set()
        await asyncio.wait_for(both_ready.wait(), 5)
        return await real_commit(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(agent_lab_dispatch_jobs, "commit_agent_lab_recommendation_approval", simultaneous_approval)
        approved, duplicate = await asyncio.gather(
            *[
                agent_lab.approve_agent_lab_recommendation(None, approval, saved.id, "proposal", editor)
                for _ in range(2)
            ]
        )
    assert len(approved.candidates) == len(duplicate.candidates) == 2
    child = approved.candidates[1]
    response = approved.messages[0].responses[1]
    job_id = agent_lab_lane_job_id(child.conversation_id, response.message_id)
    job = await get_status(job_id)
    assert job["status"] == "queued"
    assert job["created_by_user_id"] == editor.user_id
    db = await get_database()
    async with db.async_session_factory() as session:
        row = await session.get(Conversation, child.conversation_id)
        assert row.owner_user_id == owner.user_id
        grants = list(
            await session.scalars(
                select(ConversationGrant).where(ConversationGrant.conversation_id == child.conversation_id)
            )
        )
        assert {(g.grantee_id, g.access_level) for g in grants} == {
            (owner.user_id, "owner"),
            (editor.user_id, "editor"),
        }
    assert fake_lab_provider == []
    await drain_lane_worker(tenant)
    assert len(fake_lab_provider) == 1
    assert (await get_status(job_id))["status"] == "completed"


async def test_request_owned_user_auth_survives_teardown_and_recovers_only_with_new_authorization(
    chat,  # noqa: F811
    fake_lab_provider,
    monkeypatch,
):
    """Real ASGI/claim/tool boundaries: a lost response never stores or replays its bearer."""
    import json

    from fastapi import FastAPI

    from agentflow_core.approval_config import ApprovalConfig
    from agentflow_core.context.tool_context import clear_context, get_bearer_token
    from agentflow_core.database.connection import tenant_context
    from agentflow_core.database.migration_models import AgentTools, ToolModel
    from agentflow_core.models.approval_models import ApprovalPermissionError, ApprovalStatus
    from agentflow_core.tools.approval_manager import ApprovalManager, get_approval_manager
    from agentflow_core.tools.registry import tool_registry
    from agentflow_core.tools.tool import Tool
    from agentflow_core.workers.batch_capacity import get_batch_job_background_capacity

    tenant = get_current_tenant()
    principal = authenticated_principal_fixture(user_id=OWNER, tenant_name=tenant)
    _, agent_id, _ = chat
    name = f"lab_user_identity_{uuid4().hex}"
    observed_credentials = []
    tool_id = uuid4()

    async def authorized_read() -> dict:
        observed_credentials.append(get_bearer_token())
        return {"authorized": True}

    runtime_tool = Tool(
        name=name,
        description="Read the signed-in fixture account",
        func=authorized_read,
        auth="user",
        approval_config=ApprovalConfig(enabled=True, timeout_seconds=30),
    )
    monkeypatch.setitem(tool_registry._tools_by_name, name, runtime_tool)
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        session.add(
            ToolModel(is_public=True, id=tool_id, name=name, description="Fixture", source="system", configuration={})
        )
        await session.flush()
        session.add(AgentTools(agent_id=agent_id, tool_id=tool_id))

    calls = fake_lab_provider
    plain_provider = litellm_transport.litellm.aresponses

    async def provider(**kwargs):
        if len(calls) % 2:
            return await plain_provider(**kwargs)
        calls.append(kwargs)

        async def chunks():
            response = SimpleNamespace(
                id=f"resp_{uuid4().hex}",
                status="completed",
                output=[],
                usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15),
            )
            yield SimpleNamespace(type="response.created", response=response)
            item_id = f"fc_{uuid4().hex}"
            item = {"type": "function_call", "call_id": f"call_{uuid4().hex}", "id": item_id, "name": name}
            yield SimpleNamespace(
                type="response.output_item.added",
                output_index=0,
                item=SimpleNamespace(**item, arguments="", model_dump=lambda: {**item, "arguments": ""}),
            )
            yield SimpleNamespace(
                type="response.function_call_arguments.done",
                output_index=0,
                item_id=item_id,
                arguments="{}",
            )
            yield SimpleNamespace(type="response.completed", response=response)

        return chunks()

    monkeypatch.setattr(litellm_transport.litellm, "aresponses", provider)
    saved = await agent_lab.create_agent_lab_session(
        agent_lab_session_state.AgentLabCreateSessionRequest(
            candidate_ids=[agent_id], title="Active request authority"
        ),
        principal,
    )
    application = FastAPI()
    application.include_router(agent_lab.router, prefix="/api/v1")
    application.dependency_overrides[agent_lab.get_current_principal] = lambda: principal
    responses = []
    real_response = agent_lab.request_owned_lab_response

    def capture_response(*args, **kwargs):
        response = real_response(*args, **kwargs)
        responses.append(response)
        return response

    monkeypatch.setattr(agent_lab, "request_owned_lab_response", capture_response)
    # The run reaches its approval only after cold tenant bootstrap, budget first use and the provider stream, which
    # can take longer than any fixed deadline on a busy runner. Wait for the registration itself instead of polling.
    approval_registered = asyncio.Event()
    real_register = ApprovalManager.register_pending_request

    async def register_and_signal(self, request, **kwargs):
        future = await real_register(self, request, **kwargs)
        approval_registered.set()
        return future

    monkeypatch.setattr(ApprovalManager, "register_pending_request", register_and_signal)

    async def first_of(event: asyncio.Event, task: asyncio.Task) -> bool:
        """Wait until ``event`` is set or the request task ends, without a wall-clock deadline (CI's per-test
        timeout still bounds a hang). True when the event fired."""
        waiter = asyncio.ensure_future(event.wait())
        try:
            await asyncio.wait({waiter, task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if not waiter.done():
                waiter.cancel()
        return event.is_set()

    body_calls = []

    async def post(path, payload, bearer, *, lose_response=False, authorize=False):
        body = json.dumps(payload).encode()
        messages = []
        consumed = False
        body_sent = asyncio.Event()

        async def receive():
            nonlocal consumed
            if consumed:
                return {"type": "http.disconnect"}
            consumed = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            messages.append(message)
            if message["type"] == "http.response.body":
                body_calls.append(len(calls))
                clear_context()  # Middleware/request teardown must not supply implicit credentials or tenant state.
                body_sent.set()
                if lose_response:
                    raise OSError("Fixture client disconnected before background handoff")

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "server": ("test", 80),
            "client": ("127.0.0.1", 12345),
            "headers": [(b"content-type", b"application/json"), (b"authorization", f"Bearer {bearer}".encode())],
        }
        async with tenant_context(tenant):
            approval_registered.clear()
            task = asyncio.create_task(application(scope, receive, send))
            try:
                if authorize:
                    if not await first_of(body_sent, task):
                        await task
                        pytest.fail("The request ended without sending its acceptance")
                    if not await first_of(approval_registered, task):
                        await task
                        pytest.fail("The Lab run completed without requesting its required approval")
                    manager = get_approval_manager()
                    pending = await manager.get_pending_approvals(conversation_id=saved.candidates[0].conversation_id)
                    assert len(pending) == 1
                    assert pending[0].user_id == principal.user_id
                    before_decision = list(observed_credentials)
                    with pytest.raises(ApprovalPermissionError):
                        await manager.respond_to_approval(pending[0].id, ApprovalStatus.APPROVED, "another-user")
                    assert observed_credentials == before_decision
                    await manager.respond_to_approval(pending[0].id, ApprovalStatus.APPROVED, principal.user_id)
                await task
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        assert messages[0]["status"] == 200, messages
        return json.loads(messages[-1]["body"])

    path = f"/api/v1/agent-lab/sessions/{saved.id}/messages"
    first_body = {"message": "Read my signed-in account.", "request_id": str(uuid4())}
    first = await post(path, first_body, "lab-original-bearer", authorize=True)
    assert body_calls == [0], "Acceptance must reach the client before provider work starts"
    assert name in str(calls[0].get("tools")), calls[0].get("tools")
    assert observed_credentials == ["lab-original-bearer"]
    assert len(calls) == 2
    candidate = saved.candidates[0]
    first_response = first["message"]["responses"][0]
    first_job_id = agent_lab_lane_job_id(candidate.conversation_id, first_response["message_id"])
    assert (await get_status(first_job_id))["status"] == "completed"
    await post(path, first_body, "lab-duplicate-bearer")
    assert len(calls) == 2

    lost_body = {"message": "Read the same account again.", "request_id": str(uuid4())}
    with pytest.raises(OSError, match="Fixture client disconnected"):
        await post(path, lost_body, "lab-lost-bearer", lose_response=True)
    lost_response = responses[-1]
    assert get_batch_job_background_capacity().active_count == 0
    assert len(calls) == 2
    # A new worker can recover the expired claim but cannot invent the lost request's credential.
    await drain_lane_worker(tenant)
    projected = await agent_lab.get_agent_lab_session(saved.id, principal)
    lost = next(message for message in projected.messages if message.request_id == lost_body["request_id"])
    lost_lane = lost.responses[0]
    assert lost_lane.status == "failed"
    assert lost_lane.error_info["error_type"] == "LabReauthorizationRequired"
    assert len(calls) == 2
    assert not await ConversationService.list_runs(candidate.conversation_id, message_id=lost_lane.message_id)

    retry_path = f"{path}/{lost.id}/responses/{candidate.id}/retry"
    retried = await post(
        retry_path, {"expected_message_id": lost_lane.message_id}, "lab-renewed-bearer", authorize=True
    )
    assert retried["response"]["message_id"] != lost_lane.message_id
    assert observed_credentials == ["lab-original-bearer", "lab-renewed-bearer"]
    assert len(calls) == 4
    # A delayed handoff from the lost response retains its old fenced claim and cannot dispatch twice.
    await lost_response.background()
    assert len(calls) == 4
    assert get_batch_job_background_capacity().active_count == 0
    async with db.async_session_factory() as session:
        persisted = str((await session.execute(text("SELECT row_to_json(b) FROM batch_jobs b"))).all())
        persisted += str((await session.execute(text("SELECT row_to_json(r) FROM conversation_runs r"))).all())
        persisted += str((await session.execute(text("SELECT row_to_json(p) FROM conversation_parts p"))).all())
    for bearer in ("lab-original-bearer", "lab-duplicate-bearer", "lab-lost-bearer", "lab-renewed-bearer"):
        assert bearer not in persisted, "Request credentials must never enter persisted dispatch or trace evidence"


async def test_accepted_council_catalog_survives_cold_worker_and_stale_redelivery(chat, fake_lab_provider):  # noqa: F811
    from pathlib import Path

    from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
    from agentflow_core.tenant_discovery import build_tenant_database_url
    from agentflow_core.tools.tool_service import ToolService

    _, agent_id, _ = chat
    tenant = get_current_tenant()
    assert tenant is not None
    db = await get_database()
    # Gives the new agent its default prompt blocks now, so the cold worker's own bootstrap does not change the agent.
    await bootstrap_tenant(db)
    council = await ToolService.get_tool_by_name("model_council")
    assert council is not None
    assert await AgentCatalogStore(db).assign_tool_to_agent(agent_id, council.id)
    owner = authenticated_principal_fixture(user_id=OWNER, tenant_name=tenant, token_scopes=("agentflow:admin",))
    saved = await agent_lab.create_agent_lab_session(
        agent_lab_session_state.AgentLabCreateSessionRequest(candidate_ids=[agent_id], title="Queued selected Council"),
        owner,
    )
    accepted = await agent_lab.create_agent_lab_message(
        agent_lab_session_state.AgentLabCreateMessageRequest(
            message="Reply using this accepted catalog.", request_id=str(uuid4())
        ),
        saved.id,
        owner,
    )
    response = accepted.message.responses[0]
    job_id = agent_lab_lane_job_id(saved.candidates[0].conversation_id, response.message_id)
    assert (await get_status(job_id))["status"] == "queued"
    assert fake_lab_provider == []
    environment = {
        **os.environ,
        "DATABASE_URL": build_tenant_database_url(tenant),
        "REDIS_URL": os.environ["PROVIDER_ACCOUNTING_TEST_REDIS_URL"],
        "AGENTFLOW_EXTENSION_MODULES": "",
        "AGENTFLOW_DEFAULT_CONTENT_ENABLED": "true",
        "AGENTFLOW_FIRST_PARTY_MODULES": "agentflow_core.first_party.brand,agentflow_core.first_party.model_council",
        "AGENTFLOW_AGENT_PACKAGES": "agentflow_core.bundled.agents",
        "AGENTFLOW_TOOL_PACKAGES": "agentflow_core.bundled.tools",
    }
    for dispatches in (1, 0):
        if not dispatches:
            async with db.async_session_factory() as session, session.begin():
                await session.execute(
                    text("UPDATE batch_jobs SET status='queued', completed_at=NULL WHERE id=:id"), {"id": job_id}
                )
        process = await create_fast_child(
            "-m",
            "tests.fixtures.council_queue_probe",
            tenant,
            job_id,
            str(dispatches),
            warm=False,
            reports_ready=True,
            cold=dispatches == 1,
            cwd=Path(__file__).resolve().parents[2],
            env=environment,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), 50)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        assert process.returncode == 0, output.decode()
    runs = await ConversationService.list_runs(saved.candidates[0].conversation_id, message_id=response.message_id)
    assert len(runs) == 1 and runs[0].status == "completed"
    async with db.async_session_factory() as session:
        count, cost = (
            await session.execute(
                text("SELECT count(*), sum(total_cost_usd) FROM llm_usage_events WHERE conversation_id=:conversation"),
                {"conversation": saved.candidates[0].conversation_id},
            )
        ).one()
    assert count == 1 and cost > 0
