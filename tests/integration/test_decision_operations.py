"""A decision result is routable only after real monetary admission and durable settlement."""

import asyncio
from decimal import Decimal
import json
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa

from agentflow_core.batch import job_store
from agentflow_core.context.tool_context import current_auth_principal
from agentflow_core.database.admission_retry import acquire_with_retry
from agentflow_core.database.connection import get_database
from agentflow_core.database.errors import DatabaseBusyError
from agentflow_core.decisions import jobs, service
from agentflow_core.decisions.models import DecisionRequest, DecisionResponse, DecisionRetry, DecisionSubmission
from agentflow_core.execution import run_callback_delivery
from agentflow_core.job_control.job_metadata import parse_metadata_dict
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.utils.async_tasks import drain_background_tasks
from agentflow_core.workers.batch_capacity import BatchJobBackgroundCapacity
from agentflow_core.workers.batch_worker import BatchJobWorker, _request_payload_from_job
from tests.fixtures.internal_proxy import configure_test_internal_proxy
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]
MODEL = "openrouter/typesafe/jev-1.14"


async def test_live_item_progress_distinguishes_queued_processing_and_settled_work(
    processing_tenant, funded_processing_tenant, monkeypatch
):

    budget, _, _ = funded_processing_tenant
    principal, dispatches = native_decision_runtime(monkeypatch, processing_tenant, budget)
    provider = service.request_decision
    started, release = asyncio.Event(), asyncio.Event()

    async def gated_provider(**kwargs):
        started.set()
        await release.wait()
        return await provider(**kwargs)

    monkeypatch.setattr(service, "request_decision", gated_provider)
    token = current_auth_principal.set(principal)
    task = None
    try:
        queued = await jobs.submit_decisions(
            DecisionSubmission(
                request_id=str(uuid4()),
                blocking=False,
                max_concurrent=1,
                items=[{"id": "first", "state": "One"}, {"id": "second", "state": "Two"}],
                questions={"research": {"type": "noul", "instructions": "Needs research?"}},
            ),
            principal,
        )
        assert [item.status for item in queued.progress.items] == ["pending", "pending"]
        job = await job_store.get_status(queued.id)
        metadata = parse_metadata_dict(job["metadata"])
        worker = BatchJobWorker(processing_tenant)
        task = asyncio.create_task(
            worker._background_job_factory(job, "decision", metadata, _request_payload_from_job(job, metadata))()
        )
        await asyncio.wait_for(started.wait(), 30)
        active = await jobs.decision_status(queued.id, principal)
        assert [(item.id, item.status) for item in active.progress.items] == [
            ("first", "processing"),
            ("second", "pending"),
        ]
        assert active.progress.processing == active.progress.pending == 1
        assert active.results == []
        release.set()
        await task
        settled = await jobs.decision_status(queued.id, principal)
        assert [item.status for item in settled.progress.items] == ["succeeded", "succeeded"]
        assert len(dispatches) == 2
    finally:
        release.set()
        if task is not None:
            await task
        current_auth_principal.reset(token)


async def test_transient_result_checkout_refusal_does_not_lose_or_repeat_a_paid_decision(
    processing_tenant, funded_processing_tenant, monkeypatch
):
    budget, _, _ = funded_processing_tenant
    principal, dispatches = native_decision_runtime(monkeypatch, processing_tenant, budget)
    save = job_store.save_results
    refused = False

    async def save_after_contention(*args, **kwargs):
        async def checkout():
            nonlocal refused
            if not refused:
                refused = True
                raise DatabaseBusyError(scope="tenant", retry_after_seconds=1)

        await acquire_with_retry(checkout)
        return await save(*args, **kwargs)

    monkeypatch.setattr(job_store, "save_results", save_after_contention)
    token = current_auth_principal.set(principal)
    try:
        submission = DecisionSubmission(
            request_id=str(uuid4()),
            items=[{"id": "first", "state": "request one"}],
            questions={"research": {"type": "noul", "instructions": "Needs research?"}},
        )
        response = await jobs.submit_decisions(submission, principal)
        replay = await jobs.submit_decisions(submission, principal)
    finally:
        current_auth_principal.reset(token)
    assert refused
    assert response.progress.succeeded == replay.progress.succeeded == 1
    assert len(dispatches) == 1


@pytest.mark.parametrize("size", [1, 41])
async def test_decision_progress_recount_is_bounded_by_pages(
    processing_tenant, funded_processing_tenant, monkeypatch, size
):
    budget, _, _ = funded_processing_tenant
    principal, dispatches = native_decision_runtime(monkeypatch, processing_tenant, budget)
    db = await get_database()
    # A poller arriving between submission and inline execution must not steal
    # a fresh job, forcing the caller to poll and the worker to reprepare it.
    process = jobs.process_decision_job

    async def race_poller(job_id, *args, **kwargs):
        assert await job_store.mark_processing(job_id) is None
        await process(job_id, *args, **kwargs)

    monkeypatch.setattr(jobs, "process_decision_job", race_poller)
    recounts = []
    pending_reads = []

    def observe(connection, cursor, statement, parameters, context, executemany):
        if "UPDATE batch_jobs" in statement and "SELECT COUNT(*)" in statement:
            recounts.append(statement)
        if (
            "SELECT item_index, item_data" in statement
            and "FROM batch_job_items" in statement
            and "AND status IN ('pending', 'processing')" in statement
        ):
            pending_reads.append(statement)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", observe)
    token = current_auth_principal.set(principal)
    try:
        response = await jobs.submit_decisions(
            DecisionSubmission(
                request_id=str(uuid4()),
                items=[{"id": str(i), "state": f"Item {i}"} for i in range(size)],
                questions={"research": {"type": "noul", "instructions": "Needs research?"}},
            ),
            principal,
        )
    finally:
        current_auth_principal.reset(token)
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", observe)
    assert len(dispatches) == size
    assert response.progress.succeeded == response.progress.total == size
    assert response.progress.pending == response.progress.processing == 0
    assert len(recounts) == (size + 39) // 40
    # Fresh inline requests already have their items. Short final pages need no empty probe.
    assert len(pending_reads) == (0 if size <= 40 else 2)


def native_decision_runtime(monkeypatch, tenant, budget):
    from agentflow_core.llm.providers import openrouter

    monkeypatch.setenv("ENCRYPTION_KEY", "00" * 32)
    principal = authenticated_principal_fixture(
        user_id="decision-owner", tenant_name=tenant, runtime_budget_context=budget
    )
    llm = service.get_tenant_llm_service()
    policy = TenantModelPolicy(
        mode="platform",
        configured_providers=frozenset({"openrouter"}),
        allowed_models=frozenset(),
        enabled_models=frozenset({MODEL}),
        default_decision_model=MODEL,
    )
    monkeypatch.setattr(llm, "get_model_configuration_snapshot", AsyncMock(return_value=([], policy, {})))
    monkeypatch.setattr(
        llm,
        "resolve_litellm_credentials",
        AsyncMock(
            return_value=ResolvedLiteLLMCredentials(
                params={"api_key": "test-only"},
                billing_scope_id="local-development",
                credential_version_id="local-development",
            )
        ),
    )
    dispatches = []

    async def provider(request):
        db = await get_database()
        async with db.async_session_factory() as session:
            attempts = (
                (
                    await session.execute(
                        sa.text("SELECT phase FROM provider_attempt_evidence WHERE model_name=:model"), {"model": MODEL}
                    )
                )
                .scalars()
                .all()
            )
            assert "dispatchable" in attempts, "No provider traffic before committed monetary admission"
        dispatches.append(json.loads(request.content))
        payload = {
            "id": f"provider-{len(dispatches)}",
            "model": "typesafe/jev-1.14-20261014",
            "provider": "TypeSafe",
            "answers": {"research": {"type": "noul", "noul": 0.8, "confidence": 0.8}},
            "usage": {"input_tokens": 20, "output_tokens": 0, "cost": 0.00000123},
        }
        return httpx.Response(200, content=json.dumps(payload).encode())

    client = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    monkeypatch.setattr(openrouter, "get_shared_http_client", lambda: client)
    return principal, dispatches


@pytest.mark.parametrize("mode", ["blocking", "immediate", "at-capacity"])
async def test_decision_operation_has_one_charge_per_item_across_replay(
    processing_tenant, funded_processing_tenant, monkeypatch, mode
):
    blocking = mode == "blocking"
    capacity = BatchJobBackgroundCapacity(1)
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.llm_decisions.get_batch_job_background_capacity", lambda: capacity
    )
    occupied = capacity.try_acquire(tenant="other", operation="decision") if mode == "at-capacity" else None
    client_factory = MagicMock()
    post = client_factory.return_value.__aenter__.return_value.post
    post.return_value.__aenter__.return_value.status = 200
    monkeypatch.setattr(
        run_callback_delivery, "assert_url_fetch_allowed", AsyncMock(return_value="https://callback.example/complete")
    )
    monkeypatch.setattr(run_callback_delivery, "create_http_session", client_factory)
    budget, fence, authority = funded_processing_tenant
    principal, dispatches = native_decision_runtime(monkeypatch, processing_tenant, budget)
    request = DecisionSubmission(
        request_id=str(uuid4()),
        blocking=blocking,
        items=[{"id": "first", "state": "request one"}, {"id": "second", "state": "request two"}],
        questions={"research": {"type": "noul", "instructions": "Needs external research?"}},
        callback={
            "url": "https://callback.example/complete",
            "secret": "test-only-callback-secret-that-is-long-enough",
        },
    )
    token = current_auth_principal.set(principal)
    try:
        from fastapi import FastAPI

        from agentflow_core.app.endpoints.llm_decisions import router
        from agentflow_core.app.middleware.auth import get_current_principal

        app = FastAPI()
        app.include_router(router, prefix="/api/v1")
        app.dependency_overrides[get_current_principal] = lambda: principal
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://decision.test") as client:
            payload = request.model_dump(mode="json")
            payload["callback"]["secret"] = request.callback.secret.get_secret_value()
            submitted = await client.post("/api/v1/llm/decisions", json=payload)
            assert submitted.status_code == 200, submitted.text
            response = DecisionResponse.model_validate(submitted.json())
            assert request.callback.secret.get_secret_value() not in submitted.text
            if not blocking:
                assert response.status == "queued"
            await drain_background_tasks()
            if occupied is not None:
                assert dispatches == []
                assert capacity.waiting_tenant_count == 0
                occupied.release()
                job = await job_store.get_status(response.id)
                metadata = parse_metadata_dict(job["metadata"])
                worker = BatchJobWorker(processing_tenant)
                await worker._background_job_factory(
                    job, "decision", metadata, _request_payload_from_job(job, metadata)
                )()
                await drain_background_tasks()
            assert capacity.active_count == 0
            retrieved = await client.get(f"/api/v1/llm/decisions/requests/{request.request_id}")
            assert retrieved.status_code == 200
            response = await jobs.decision_status(response.id, principal)
            assert retrieved.json() == response.model_dump(mode="json")
        assert response.status == "completed"
        assert [(item.id, item.status, item.answers["research"].noul) for item in response.results] == [
            ("first", "succeeded", 0.8),
            ("second", "succeeded", 0.8),
        ]
        replay = await jobs.submit_decisions(request, principal)
        assert replay == response
        assert await jobs.cancel_decision_request(request.request_id, principal) == response
        assert len(dispatches) == 2
        stop_id = str(uuid4())
        stopped = await jobs.cancel_decision_request(stop_id, principal)
        assert stopped.status == "cancelled"
        assert stopped.model is None
        suppressed = await jobs.submit_decisions(request.model_copy(update={"request_id": stop_id}), principal)
        assert suppressed.status == "cancelled"
        assert suppressed.results == []
        assert len(dispatches) == 2
        db = await get_database()
        async with db.async_session_factory() as session:
            post.assert_called_once()
            body = json.loads(post.call_args.kwargs["data"])
            assert body["message_id"] == request.request_id
            assert body["run_id"] == response.id
            assert body["run_status"] == "completed"
            rows = (
                await session.execute(
                    sa.text(
                        "SELECT phase, reserved_ceiling_usd FROM provider_attempt_evidence WHERE model_name=:model"
                    ),
                    {"model": MODEL},
                )
            ).all()
            assert rows == [("settled", Decimal("0.01101005")), ("settled", Decimal("0.01101005"))]
            payloads = (
                (
                    await session.execute(
                        sa.text(
                            "SELECT transition.payload FROM provider_attempt_transitions transition "
                            "JOIN provider_attempt_evidence attempt ON attempt.attempt_id=transition.attempt_id "
                            "WHERE transition.phase='settled' AND attempt.usage_event_key LIKE :prefix"
                        ),
                        {"prefix": f"decision:{response.id}:%"},
                    )
                )
                .scalars()
                .all()
            )
            assert len(payloads) == 2
            assert all(Decimal(payload["total_cost_usd"]) == Decimal("0.00000123") for payload in payloads)
            assert all(payload["user_id"] == principal.user_id for payload in payloads)
            assert all(payload["metadata"]["operation"] == "decision" for payload in payloads)
        assert (await authority.read(fence)).settled_usd == Decimal("0.00000246")
        with pytest.raises(jobs.DecisionConflict):
            await jobs.submit_decisions(request.model_copy(update={"model": MODEL}), principal)
        other = authenticated_principal_fixture(user_id="other", tenant_name=processing_tenant)
        with pytest.raises(LookupError):
            await jobs.decision_status(response.id, other)
    finally:
        current_auth_principal.reset(token)


async def test_restart_preserves_completed_items_and_refuses_to_redispatch_uncertain_items(
    processing_tenant, funded_processing_tenant, monkeypatch
):
    from agentflow_core.context.usage import LLMUsageContext

    budget, fence, authority = funded_processing_tenant
    principal, dispatches = native_decision_runtime(monkeypatch, processing_tenant, budget)
    request = DecisionSubmission(
        request_id=str(uuid4()),
        blocking=False,
        max_concurrent=1,
        items=[{"id": name, "state": name} for name in ("saved", "uncertain", "pending")],
        questions={"research": {"type": "noul", "instructions": "Needs research?"}},
    )
    token = current_auth_principal.set(principal)
    try:
        queued = await jobs.submit_decisions(request, principal)
        ownership = await job_store.mark_processing(queued.id)
        assert ownership is not None
        assert await jobs._claim_items(ownership, [0, 1]) == {0, 1}
        native_request = DecisionRequest.model_validate(
            request.model_dump(exclude={"request_id", "blocking", "callback"})
        )
        prepared = await service.prepare_decision(native_request, processing_tenant)
        saved = await service.evaluate_decision_item(
            item=request.items[0],
            request=native_request,
            prepared=prepared,
            tenant_id=processing_tenant,
            usage_context=LLMUsageContext(budget_context=budget),
            usage_event_key=f"decision:{queued.id}:0",
        )
        await job_store.save_results(
            ownership, [{"index": 0, "success": True, "result": saved.model_dump(mode="json"), "error": None}]
        )
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            await session.execute(
                sa.text("UPDATE batch_jobs SET lease_expires_at=now()-interval '1 minute' WHERE id=:id"),
                {"id": queued.id},
            )
        assert await job_store.recover_stale_batch_jobs() == 1
        job = await job_store.get_status(queued.id)
        metadata = parse_metadata_dict(job["metadata"])
        await jobs.process_decision_job(
            queued.id, _request_payload_from_job(job, metadata), processing_tenant, principal.user_id
        )
        response = await jobs.decision_status(queued.id, principal)
        assert response.status == "completed"
        assert [(item.id, item.status) for item in response.results] == [
            ("saved", "succeeded"),
            ("uncertain", "submission_unknown"),
            ("pending", "succeeded"),
        ]
        assert len(dispatches) == 2
        assert response.results[0] == saved
        assert (await authority.read(fence)).settled_usd == Decimal("0.00000246")
        assert await jobs.submit_decisions(request, principal) == response
        with pytest.raises(jobs.DecisionConflict):
            await jobs.retry_decisions(
                queued.id, DecisionRetry(request_id=str(uuid4()), item_ids=["uncertain"]), principal
            )
    finally:
        current_auth_principal.reset(token)


@pytest.mark.parametrize("blocking", [True, False], ids=["tool-blocking", "tool-background"])
async def test_agent_tool_and_background_tool_share_native_paid_decisions(
    processing_tenant, funded_processing_tenant, monkeypatch, blocking
):
    from agentflow_core.agents.agent import Agent
    from agentflow_core.agents.response_write_fences import bind_response_root, standalone_conversation_writer
    from agentflow_core.agents.tool_executor import ToolExecutor
    from agentflow_core.bundled.tools.internal.evaluate_decisions import evaluate_decisions
    from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
    from agentflow_core.conversation_management.conversation_service import ConversationService
    from agentflow_core.execution.runtime_context import RuntimeContext
    from agentflow_core.models.executable import ExecutionContext
    from agentflow_core.tools.runtime_context import ToolRuntimeSnapshot
    from agentflow_core.utils.service_registry import ServiceRegistry
    from agentflow_core.workers.background_execution import process_tool_job
    from tests.fixtures.principals import set_full_context_fixture
    from tests.utils.mock_services import MockLLMService

    budget, fence, authority = funded_processing_tenant
    principal, dispatches = native_decision_runtime(monkeypatch, processing_tenant, budget)
    configure_test_internal_proxy(monkeypatch)
    set_full_context_fixture(None, processing_tenant, principal.user_id, auth_principal=principal)
    from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

    use_tenant_model_policy(
        monkeypatch, platform_model_policy(enabled={MODEL, "openai/gpt-5.4-mini"}), tenant_id=processing_tenant
    )
    ServiceRegistry.register("llm_service", MockLLMService())
    agent = Agent(name="DecisionFlowAgent")
    tool = evaluate_decisions.get()
    schema = json.dumps(tool.parameters_schema_without(frozenset()))
    assert '"probability"' in schema and '"noul"' not in schema
    agent.register_tool(tool)
    conversation = await ConversationService.create_conversation(title="Decision flow", owner_user_id=principal.user_id)
    context = ExecutionContext(
        call_id=f"root_{uuid4().hex}",
        conversation_id=conversation.id,
        message_id=f"message_{uuid4().hex}",
        stream=False,
        verbose=False,
        conversation_history=[],
        budget_context=budget,
    )
    executor = ToolExecutor(tool_manager=agent.tool_manager, memory_manager=agent.memory_manager, agent_name=agent.name)
    arguments = {
        "items": [{"id": "one", "state": "Find the latest filing"}],
        "questions": {"research": {"type": "probability", "instructions": "Needs research?"}},
        "blocking": blocking,
    }
    async with standalone_conversation_writer(
        conversation_id=conversation.id,
        call_id=context.call_id,
        parent_call_id=context.parent_call_id,
        user_id=principal.user_id,
        message_id=context.message_id,
        agent_id=agent._db_agent_id,
    ) as run:
        assert run is not None
        with bind_response_root(context.call_id):
            async for _ in executor.execute(
                tool_calls=[
                    {
                        "id": "decision-tool-call",
                        "type": "function",
                        "function": {"name": tool.name, "arguments": json.dumps(arguments)},
                    }
                ],
                context=context,
                request_context=RuntimeContext(memory_enabled=False, budget_context=budget),
                content="",
            ):
                pass
            assert await settle_conversation_run(run_id=run.id, status="completed") is None
    if not blocking:
        assert dispatches == []
        (task,) = context.get_custom_metrics()["background_tasks"]
        job = await job_store.get_status(task["task_id"])
        config = job_store.parse_job_metadata(job)["config"]
        # Jobs queued by the previous tool version carry the provider spelling.
        queued_args = json.loads(config["raw_args"])
        queued_args["questions"]["research"]["type"] = "noul"
        await process_tool_job(
            task["task_id"],
            tool_obj=tool,
            raw_args=json.dumps(queued_args),
            tool_call_id=config["tool_call_id"],
            tool_name=config["tool_name"],
            conversation_id=config["conversation_id"],
            message_id=config["message_id"],
            parent_call_id=config["parent_call_id"],
            root_call_id=config["root_call_id"],
            runtime_snapshot=ToolRuntimeSnapshot.from_payload(config["tool_runtime"]),
        )
        assert (await job_store.get_status(task["task_id"]))["status"] == "completed"
    parts = await ConversationService.get_conversation_parts(conversation.id, limit=None)
    (response,) = [part for part in parts if part.part_type == "tool_response"]
    assert response.output_data["status"] == "completed"
    assert response.output_data["questions"]["research"]["type"] == "probability"
    assert response.output_data["results"][0]["answers"]["research"] == {
        "type": "probability",
        "probability": 0.8,
        "confidence": 0.8,
    }
    assert len(dispatches) == 1
    assert (await authority.read(fence)).settled_usd == Decimal("0.00000123")
