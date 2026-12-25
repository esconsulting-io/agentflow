"""Database regressions for conversation-run compare-and-set transitions."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from datetime import timedelta
from importlib import import_module

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from agentflow_core import conversation_part_store
from agentflow_core.agents import message_queue
from agentflow_core.app.endpoints.conversation_principal import resolve_conversation_principal
from agentflow_core.chat_runs import agent_chat_runtime
from agentflow_core.chat_runs.agent_chat_runtime import record_conversation_run_event_markers
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations import retained_run_cancellation
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.conversation_store import ConversationStore
from agentflow_core.database.job_control import job_identity
from agentflow_core.database.tenant_registry import TenantDatabaseRegistrySettings
from agentflow_core.execution.run_writes import conversation_run_store
from agentflow_core.job_admission import JobMetadata
from agentflow_core.models.executable import Event, EventType
from agentflow_core.utils.datetime_utils import utc_now_aware
from tests.fixtures.principals import canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory

_TEST_USER_ID = canonical_test_user_id(RealTestDataFactory.create_unique_id("run-owner"))

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("processing_tenant"),
]


@pytest.fixture
async def run_row(processing_tenant: str):
    suffix = RealTestDataFactory.create_unique_id("run-cas")
    conversation_id = f"run-cas-conversation-{suffix}"
    run_id = f"run-cas-{suffix}"
    old = utc_now_aware() - timedelta(hours=1)
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                """
                INSERT INTO conversations (id, title, owner_user_id, created_at, updated_at, origin_type)
                VALUES (:id, 'Run CAS', :user_id, :old, :old, 'user_chat')
                """
            ),
            {"id": conversation_id, "user_id": _TEST_USER_ID, "old": old},
        )
        await session.execute(
            sa.text(
                """
                INSERT INTO conversation_runs (
                    id, conversation_id, user_id, status, started_at, updated_at, extra_metadata
                ) VALUES (:run_id, :conversation_id, :user_id, 'running', :old, :old, '{}'::jsonb)
                """
            ),
            {"run_id": run_id, "conversation_id": conversation_id, "user_id": _TEST_USER_ID, "old": old},
        )
        await session.commit()
    yield run_id, conversation_id
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM conversations WHERE id = :id"), {"id": conversation_id})
        await session.commit()


@pytest.mark.asyncio
async def test_heartbeat_before_stale_cas_preserves_live_run(run_row) -> None:
    run_id, _ = run_row
    stale_snapshot = await ConversationService.get_run(run_id)
    assert stale_snapshot is not None
    assert await ConversationService.refresh_run_activity(run_id) is not None
    assert await ConversationService.reap_orphaned_run(stale_snapshot) is None
    current = await ConversationService.get_run(run_id)
    assert current is not None
    assert current.status == "running"
    assert current.error_info is None


@pytest.mark.asyncio
async def test_first_terminal_outcome_is_immutable(run_row) -> None:
    run_id, _ = run_row
    db = await get_database()
    checkouts = []

    def checkout(*_args):
        checkouts.append(1)

    assert db.engine is not None
    sa.event.listen(db.engine.sync_engine, "checkout", checkout)
    try:
        cancelled = await conversation_run_store(db).finalize_conversation_run_if_open(
            run_id, status="cancelled", error_info=None
        )
    finally:
        sa.event.remove(db.engine.sync_engine, "checkout", checkout)
    assert len(checkouts) == 1
    assert cancelled is not None
    assert cancelled.status == "cancelled"
    completed_at = cancelled.completed_at
    updated_at = cancelled.updated_at

    assert await ConversationService.finalize_run(run_id, status="completed") is None
    assert await ConversationService.refresh_run_activity(run_id) is None
    current = await ConversationService.get_run(run_id)
    assert current is not None
    assert current.status == "cancelled"
    assert current.completed_at == completed_at
    assert current.updated_at == updated_at


async def test_completed_run_waits_out_database_admission_saturation(run_row, monkeypatch) -> None:
    """A finished judge response must survive a transient full tenant admission gate."""
    run_id, _ = run_row
    db = await get_database()
    settings = TenantDatabaseRegistrySettings.from_env()
    saturation = asyncio.Event()
    warning = agent_chat_runtime.logger.warning

    def observe_saturation(*args, **kwargs):
        if kwargs.get("event") == "conversation_run.finalize_admission_retry":
            saturation.set()
        return warning(*args, **kwargs)

    monkeypatch.setattr(agent_chat_runtime.logger, "warning", observe_saturation)
    completion = None
    try:
        async with AsyncExitStack() as held:
            for _ in range(settings.tenant_admission_limit):
                await held.enter_async_context(db.async_session_factory())
            completion = asyncio.create_task(
                agent_chat_runtime.settle_conversation_run(run_id=run_id, status="completed")
            )
            await asyncio.wait_for(saturation.wait(), timeout=5)
        assert await asyncio.wait_for(completion, timeout=5) is None
    finally:
        if completion is not None and not completion.done():
            completion.cancel()
            await asyncio.gather(completion, return_exceptions=True)

    saved = await ConversationService.get_run(run_id)
    assert saved is not None
    assert saved.status == "completed"
    assert saved.error_info is None
    assert await ConversationService.finalize_run(run_id, status="failed") is None


@pytest.mark.asyncio
async def test_stale_recovery_winner_rejects_delayed_completion(run_row) -> None:
    run_id, _ = run_row
    stale_snapshot = await ConversationService.get_run(run_id)
    assert stale_snapshot is not None
    failed = await ConversationService.reap_orphaned_run(stale_snapshot)
    assert failed is not None
    assert await ConversationService.finalize_run(run_id, status="completed") is None
    current = await ConversationService.get_run(run_id)
    assert current is not None
    assert current.status == "failed"
    assert current.error_info and current.error_info["error_type"] == "OrphanedConversationRun"
    assert current.metadata["orphan_recovered"] is True


@pytest.mark.asyncio
async def test_late_marker_projection_cannot_resurrect_terminal_run(run_row) -> None:
    run_id, conversation_id = run_row
    terminal = await ConversationService.finalize_run(run_id, status="failed", error_info={"error_type": "failed"})
    assert terminal is not None
    marker_id = RealTestDataFactory.create_unique_id("marker")

    await ConversationService.project_marker_and_run_status(
        marker_id=marker_id,
        conversation_id=conversation_id,
        kind="needs_approval",
        marker_state="active",
        run_id=run_id,
        source_type="approval_request",
        source_id="approval-1",
        value={"request_id": "approval-1"},
    )
    await ConversationService.project_marker_and_run_status(
        marker_id=marker_id,
        conversation_id=conversation_id,
        kind="needs_approval",
        marker_state="resolved",
        run_id=run_id,
        source_type="approval_request",
        source_id="approval-1",
        value={"request_id": "approval-1"},
    )
    db = await get_database()
    async with db.async_session_factory() as session:
        resolved_at = await session.scalar(
            sa.text("SELECT resolved_at FROM conversation_markers WHERE id = :marker_id"),
            {"marker_id": marker_id},
        )
    await ConversationService.project_marker_and_run_status(
        marker_id=marker_id,
        conversation_id=conversation_id,
        kind="needs_approval",
        marker_state="resolved",
        run_id=run_id,
        source_type="approval_request",
        source_id="approval-1",
        value={"request_id": "approval-1"},
    )

    current = await ConversationService.get_run(run_id)
    assert current is not None
    assert current.status == "failed"
    assert current.completed_at == terminal.completed_at
    async with db.async_session_factory() as session:
        marker = (
            (
                await session.execute(
                    sa.text("SELECT state, resolved_at FROM conversation_markers WHERE id = :marker_id"),
                    {"marker_id": marker_id},
                )
            )
            .mappings()
            .one()
        )
    assert marker["state"] == "resolved"
    assert marker["resolved_at"] == resolved_at


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [
        "normal",
        "owner_lost",
        "preparation_failure",
        "duplicate_accepted",
        "durable",
        "standalone",
        "standalone_foreign_actor",
        "standalone_unowned_nested",
        "compare_selected",
        "compare_stopped",
        "compare_selected_legacy",
        "compare_stopped_legacy",
    ],
)
async def test_actual_direct_producer_lifecycle_owns_generated_persistence(funded_agent_runtime, monkeypatch, outcome):
    """Invoke actual direct/standalone entrypoints; only the fixture's provider SDK is scripted."""
    import json

    from fastapi import HTTPException

    from agentflow_core.agent_catalog import shared_registry
    from agentflow_core.app import sub_agent_start_service
    from agentflow_core.app.endpoints import direct_runs
    from agentflow_core.app.endpoints.shared import SubAgentCallRequest
    from agentflow_core.batch.client_request_cancellation import prepare_client_request_scope
    from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
    from agentflow_core.cancellation import wait_for_call_inactive
    from agentflow_core.context.tool_context import get_auth_principal, set_auth_principal
    from agentflow_core.database.job_control.root_turn_authority import current_root_turn
    from agentflow_core.execution.root_turn_leases import release_root_turn
    from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
    from agentflow_core.execution.runtime_partition import bound_scope_partition
    from agentflow_core.execution_contract import RootTurnAuthorityLost
    from agentflow_core.utils.async_tasks import drain_background_tasks
    from tests.fixtures.principals import authenticated_principal_fixture

    state = funded_agent_runtime
    principal = authenticated_principal_fixture(user_id=state.owner, tenant_name=state.tenant)
    # The same canonical registry application startup installs, backed by real PG agents/relationships.
    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", DatabaseBackedRegistry(cache_enabled=False))
    if outcome.startswith("compare_"):
        compare_outcome = outcome.removesuffix("_legacy")
        legacy_source = outcome.endswith("_legacy")
        import asyncio
        import contextlib

        from fastapi import FastAPI
        import httpx

        from agentflow_core.agents.response_write_fences import bind_response_root
        from agentflow_core.app import agent_start_service as execution, compare_variant_turns
        from agentflow_core.app.endpoints import conversations as conversations_endpoint
        from agentflow_core.app.endpoints.shared import ChatResponseVariant
        from agentflow_core.batch import job_cancellation, job_store
        from agentflow_core.batch.subtree_cancellation import read_subtree_cancellation_results
        from agentflow_core.batch.subtree_cancellation_job import process_subtree_cancellation_job
        from agentflow_core.cancellation import cancel_call, deregister_call, is_call_active
        from agentflow_core.chat_runs.agent_chat_runtime import consume_agent_chat_stream
        from agentflow_core.context.call_registration import register_call
        from agentflow_core.conversations.retained_run_cancellation import stop_retained_run
        from agentflow_core.database.base import CONVERSATION_DIRECT_SHARE_GRANT_SOURCE
        from agentflow_core.execution.recording import ExecutionService
        from agentflow_core.execution.root_turn import hold_root_turn
        from agentflow_core.execution.root_turn_authority import bind_root_turn, detached_root_turn

        previous_principal = get_auth_principal()
        selector = authenticated_principal_fixture(
            user_id=canonical_test_user_id("compare-editor"), tenant_name=state.tenant
        )
        owned_conversation = None
        turn_root = RealTestDataFactory.create_unique_id("compare-turn")
        primary_entered = asyncio.Event()
        published = []
        children = {}
        recorded_stop_jobs = []
        old_cancelled = None
        response_started_at = None
        legacy_intent = None

        async def finish_recorded_stop(job_id):
            from datetime import datetime, timezone

            from agentflow_core.utils.datetime_utils import as_utc_aware

            # An early real dispatch may defer until its actual producer drains.
            # Respect that recorded delay; never edit claim/status/run_after state.
            for _ in range(3):
                job = await job_store.get_job(job_id)
                assert job is not None and job["created_by_user_id"] == state.owner
                if job["status"] == "completed":
                    break
                assert job["status"] == "queued", job
                async with (await get_database()).async_session_factory() as session:
                    run_after = await session.scalar(
                        sa.text("SELECT run_after FROM batch_jobs WHERE id=:id"), {"id": job_id}
                    )
                if run_after is not None:
                    delay = (as_utc_aware(run_after) - datetime.now(timezone.utc)).total_seconds()
                    assert delay <= 3, "Only actual producer-drain deferral is expected"
                    if delay > 0:
                        await asyncio.sleep(delay)
                if legacy_source:
                    from agentflow_core.workers.agent_jobs import process_async_job

                    # The batch worker binds the job's tenant; the legacy async job clears its context on exit.
                    async with tenant_context(state.tenant):
                        await process_async_job(
                            job_id,
                            request_payload={"operation": "subtree_cancellation", **job["metadata"]["config"]},
                            tenant_id=state.tenant,
                            user_id=state.owner,
                        )
                else:
                    await process_subtree_cancellation_job(
                        job_id=job_id,
                        request_payload={"operation": "subtree_cancellation", **job["metadata"]["config"]},
                        tenant_id=state.tenant,
                        user_id=state.owner,
                    )
            async with (await get_database()).async_session_factory() as session:
                proof = (
                    await read_subtree_cancellation_results(
                        session,
                        [job_id],
                        user_id=state.owner,
                    )
                )[job_id]
            assert (proof["status"], proof["item_count"], proof["completed_count"]) == ("completed", 1, 1)

        class Sink:
            async def publish(self, event):
                published.append(event)

            async def finish(self):
                pass

        try:
            set_auth_principal(principal)
            with bound_scope_partition(state.partition):
                owned_conversation = await ConversationService.create_conversation(
                    owner_user_id=state.owner, agent_id=state.agent_id, title="Compare ownership"
                )
                await ConversationService.upsert_grant(
                    conversation_id=owned_conversation.id,
                    grantee_type="user",
                    grantee_id=selector.user_id,
                    access_level="editor",
                    grant_source=CONVERSATION_DIRECT_SHARE_GRANT_SOURCE,
                    granted_by_user_id=state.owner,
                )
                run = await ConversationService.create_run(
                    conversation_id=owned_conversation.id,
                    root_call_id=turn_root,
                    user_id=state.owner,
                    metadata={"agent_id": state.agent_id},
                )
                agent = await shared_registry.agent_registry_slot.value.get_agent_by_id(state.agent_id)
                assert agent is not None
                token = await register_call(turn_root, tenant=state.tenant, user_id=state.owner)
                async with contextlib.AsyncExitStack() as resources:
                    resources.push_async_callback(deregister_call, turn_root)
                    lease = await resources.enter_async_context(
                        hold_root_turn(
                            tenant_id=state.tenant,
                            conversation_id=owned_conversation.id,
                            run_id=run.id,
                        )
                    )
                    with bind_root_turn(lease):
                        base_seq = await conversation_part_store.reserve_conversation_part_seq_block(
                            owned_conversation.id
                        )
                        slots = await compare_variant_turns.allocate_compare_variant_slots(
                            response_variants=[ChatResponseVariant(), ChatResponseVariant()],
                            turn_root_call_id=turn_root,
                            conversation_id=owned_conversation.id,
                            base_initial_seq=base_seq,
                            base_seq_block_end=base_seq + conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE,
                            base_request_context=RuntimeContext(
                                memory_enabled=True,
                                agent_invocation_mode=AgentInvocationMode.DIRECT,
                                budget_context=principal.runtime_budget_context,
                            ),
                            resources=resources,
                        )
                        assert slots[0].seq_block_end == base_seq + conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE
                        assert slots[1].initial_seq >= slots[0].seq_block_end
                        assert slots[1].seq_block_end == (
                            slots[1].initial_seq + conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE
                        )

                        for slot in slots:
                            call_id = RealTestDataFactory.create_unique_id("compare-detached-child")
                            job_id = job_identity.sub_agent_async_job_id(owned_conversation.id, call_id)
                            with bind_response_root(slot.root_call_id):
                                seq = await conversation_part_store.reserve_conversation_part_seq_block(
                                    owned_conversation.id, block_size=2
                                )
                                request_part = await ExecutionService.start_execution_part(
                                    call_id,
                                    owned_conversation.id,
                                    state.child_name,
                                    "sub_agent_request",
                                    {"input": "Retained detached child fixture"},
                                    parent_call_id=slot.root_call_id,
                                    root_call_id=slot.root_call_id,
                                    seq=seq,
                                    status="queued",
                                )
                                await job_store.create_job(
                                    job_id,
                                    state.owner,
                                    [],
                                    JobMetadata(
                                        operation="sub_agent_async",
                                        config={
                                            "agent_id": state.agent_id,
                                            "conversation_id": owned_conversation.id,
                                            "tool_call_id": call_id,
                                            "tool_name": state.child_name,
                                            "parent_call_id": slot.root_call_id,
                                            "root_call_id": slot.root_call_id,
                                            "depth": 1,
                                            "request_context": RuntimeContext(
                                                memory_enabled=True,
                                                background_task_id=job_id,
                                                budget_context=principal.runtime_budget_context,
                                            ).to_payload(),
                                        },
                                    ),
                                )
                            children[slot.root_call_id] = (job_id, request_part.id)

                        cancellation_signals = []
                        if compare_outcome == "compare_selected" or legacy_source:
                            from agentflow_core.batch import subtree_cancellation

                            old_call = RealTestDataFactory.create_unique_id("compare-old-cancelled")
                            old_job = job_identity.sub_agent_async_job_id(owned_conversation.id, old_call)
                            with bind_response_root(slots[0].root_call_id):
                                old_seq = await conversation_part_store.reserve_conversation_part_seq_block(
                                    owned_conversation.id, block_size=2
                                )
                                await ExecutionService.start_execution_part(
                                    old_call,
                                    owned_conversation.id,
                                    state.child_name,
                                    "sub_agent_request",
                                    {"input": "Work cancelled before response selection"},
                                    parent_call_id=slots[0].root_call_id,
                                    root_call_id=slots[0].root_call_id,
                                    seq=old_seq,
                                    status="queued",
                                )
                                assert (
                                    await job_store.create_job(
                                        old_job,
                                        state.owner,
                                        [],
                                        JobMetadata(
                                            operation="sub_agent_async",
                                            config={
                                                "agent_id": state.agent_id,
                                                "conversation_id": owned_conversation.id,
                                                "tool_call_id": old_call,
                                                "tool_name": state.child_name,
                                                "parent_call_id": slots[0].root_call_id,
                                                "root_call_id": slots[0].root_call_id,
                                                "depth": 1,
                                            },
                                        ),
                                    )
                                    is None
                                )
                                assert await job_cancellation.mark_cancelled(
                                    old_job, "Stopped before response selection"
                                )
                            old_cancelled = (old_call, old_job)
                            deliver = subtree_cancellation.deliver_call_cancellation

                            async def record_signal(call_id, **kwargs):
                                cancellation_signals.append(call_id)
                                return await deliver(call_id, **kwargs)

                            monkeypatch.setattr(subtree_cancellation, "deliver_call_cancellation", record_signal)

                        async def primary_provider():
                            primary_entered.set()
                            # Actual registered producer cancellation releases the provider,
                            # rather than inventing a terminal event or changing a run row.
                            await asyncio.wait_for(slots[0].cancellation_token.wait(), timeout=30)

                        async def other_provider():
                            nonlocal response_started_at, legacy_intent
                            await asyncio.wait_for(primary_entered.wait(), timeout=5)
                            assert await is_call_active(slots[0].cancellation_handle)
                            assert not token.is_set()
                            if compare_outcome == "compare_stopped":
                                assert await cancel_call(turn_root, tenant=state.tenant, user_id=state.owner)
                                await asyncio.wait_for(slots[1].cancellation_token.wait(), timeout=5)
                                return
                            app = FastAPI()
                            app.include_router(conversations_endpoint.router, prefix="/api/v1")
                            app.dependency_overrides[conversations_endpoint.get_conversation_principal] = lambda: (
                                selector
                            )
                            app.dependency_overrides[resolve_conversation_principal] = lambda: selector
                            with detached_root_turn():
                                set_auth_principal(selector)
                                try:
                                    with monkeypatch.context() as dispatch_profile:
                                        if legacy_source:
                                            from agentflow_core.batch import subtree_cancellation

                                            def unavailable_dispatch(*args, **kwargs):
                                                raise ConnectionError("Postcommit response dispatcher unavailable")

                                            dispatch_profile.setattr(
                                                subtree_cancellation,
                                                "schedule_subtree_cancellation",
                                                unavailable_dispatch,
                                            )
                                        async with httpx.AsyncClient(
                                            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
                                        ) as client:
                                            selected = await client.post(
                                                f"/api/v1/conversations/{owned_conversation.id}/compare/select",
                                                json={"root_call_id": slots[1].root_call_id},
                                            )
                                finally:
                                    set_auth_principal(principal)
                            assert current_root_turn() is lease and get_auth_principal() is principal
                            assert selected.status_code == 200, selected.text
                            selected_run = await ConversationService.get_run(run.id)
                            assert selected_run is not None
                            stop = selected_run.metadata["_writer_fence"]["response_stops"][slots[0].root_call_id]
                            response_started_at = stop["started_at"]
                            assert stop["requested_by"] == selector.user_id
                            recorded_stop_jobs.append(stop["job_id"])
                            stop_job = await job_store.get_job(stop["job_id"])
                            assert stop_job is not None and stop_job["created_by_user_id"] == state.owner
                            assert stop_job["metadata"]["config"]["scope_source"] == {
                                "kind": "response",
                                "run_id": run.id,
                                "response_root_call_id": slots[0].root_call_id,
                            }
                            if legacy_source:
                                assert stop_job["status"] == "queued"
                                legacy_intent = {key: value for key, value in stop.items() if key != "started_at"}
                                async with (await get_database()).async_session_factory() as session:
                                    await session.execute(
                                        sa.text(
                                            "UPDATE conversation_runs SET extra_metadata = "
                                            "extra_metadata #- CAST(:path AS text[]) "
                                            "WHERE id=:run AND conversation_id=:cid AND user_id=:owner"
                                        ),
                                        {
                                            "path": [
                                                "_writer_fence",
                                                "response_stops",
                                                slots[0].root_call_id,
                                                "started_at",
                                            ],
                                            "run": run.id,
                                            "cid": owned_conversation.id,
                                            "owner": state.owner,
                                        },
                                    )
                                    await session.commit()
                            assert not token.is_set() and not slots[1].cancellation_token.is_set()
                            assert slots[0].cancellation_token.is_set()
                            with bind_response_root(turn_root), pytest.raises(RootTurnAuthorityLost):
                                await ExecutionService.record_agent_text_segment(
                                    conversation_id=owned_conversation.id,
                                    call_id=turn_root,
                                    root_call_id=turn_root,
                                    parent_call_id=None,
                                    part_id=RealTestDataFactory.create_unique_id("discarded-late"),
                                    seq=1001,
                                    content="A revoked primary cannot append behind selection.",
                                )

                        state.on_call.update({1: primary_provider, 2: other_provider})
                        state.replies[:] = ["Selected response persists.", "Selected response persists."]

                        async def build_run(**variant):
                            # Gate only scheduling: both producers still execute
                            # actual Agent.run and the actual SDK fixture.
                            if variant["variant_root_call_id"] != turn_root:
                                await asyncio.wait_for(primary_entered.wait(), timeout=30)
                            async for event in agent.run(
                                input="Return the scripted fixture response.",
                                stream=True,
                                # Compare producers share the already prepared history;
                                # retained queued children are not fresh initial input.
                                conversation_history=[],
                                history_preloaded=True,
                                conversation_id=owned_conversation.id,
                                user_id=state.owner,
                                call_id=variant["variant_root_call_id"],
                                cancellation_token=variant["variant_cancellation_token"],
                                initial_seq=variant["variant_initial_seq"],
                                request_context=variant["variant_request_context"],
                                **variant["variant_kwargs"],
                            ):
                                yield event

                        result = await asyncio.wait_for(
                            consume_agent_chat_stream(
                                event_generator=compare_variant_turns._compare_variant_fan_out(
                                    slots=slots,
                                    turn_root_call_id=turn_root,
                                    base_kwargs={},
                                    agent_default_model="openai/gpt-5.4",
                                    build_run=build_run,
                                    turn_cancellation_token=token,
                                ),
                                sink=Sink(),
                                conversation_id=owned_conversation.id,
                                user_id=state.owner,
                                tenant_name=state.tenant,
                                agent_id=state.agent_id,
                                root_call_id=turn_root,
                                lock_lease=None,
                                conversation_run_id=run.id,
                                schedule_memory=False,
                            ),
                            timeout=30,
                        )
                        settled = await ConversationService.get_run(run.id)
                        expected = "completed" if compare_outcome == "compare_selected" else "cancelled"
                        assert settled is not None and settled.status == result.status == expected
                        parts = await ConversationService.get_conversation_parts(owned_conversation.id)
                        if compare_outcome == "compare_selected":
                            assert any(
                                p.root_call_id == slots[1].root_call_id
                                and "Selected response persists." in (p.content or "")
                                for p in parts
                            )
                            assert not any(p.root_call_id == turn_root and p.replaced_at is None for p in parts)
                        else:
                            assert all(slot.cancellation_token.is_set() for slot in slots)
                        assert len(state.provider_calls) == 2
                # Actual producers/registry handles are closed before retained
                # Stop is driven. No fake cancellation/claim outcome is supplied.
                assert current_root_turn() is None
                await drain_background_tasks(timeout=30)
                with detached_root_turn():
                    if compare_outcome == "compare_stopped":
                        with monkeypatch.context() as dispatch_profile:
                            if legacy_source:

                                async def unavailable_dispatch(*args, **kwargs):
                                    raise ConnectionError("Postcommit retained dispatcher unavailable")

                                for consumer in (message_queue, retained_run_cancellation):
                                    dispatch_profile.setattr(consumer, "process_async_job", unavailable_dispatch)
                            stopped = await stop_retained_run(settled, principal, authority="owner")
                        assert stopped.receipt.stop_job_id is not None
                        recorded_stop_jobs.append(stopped.receipt.stop_job_id)
                        if legacy_source:
                            assert (await job_store.get_job(stopped.receipt.stop_job_id))["status"] == "queued"
                            committed = await ConversationService.get_run(run.id)
                            assert committed is not None
                            assert isinstance(committed.metadata["retained_stop"]["started_at"], str)
                            legacy_intent = {
                                key: value
                                for key, value in committed.metadata["retained_stop"].items()
                                if key != "started_at"
                            }
                            async with (await get_database()).async_session_factory() as session:
                                await session.execute(
                                    sa.text(
                                        "UPDATE conversation_runs SET extra_metadata = "
                                        "extra_metadata #- '{retained_stop,started_at}' "
                                        "WHERE id=:run AND conversation_id=:cid AND user_id=:owner"
                                    ),
                                    {"run": run.id, "cid": owned_conversation.id, "owner": state.owner},
                                )
                                await session.commit()
                    for stop_job_id in recorded_stop_jobs:
                        await finish_recorded_stop(stop_job_id)
                if old_cancelled is not None:
                    assert set(old_cancelled).isdisjoint(cancellation_signals)
                    assert children[slots[0].root_call_id][0] in cancellation_signals
                    assert (await job_store.get_status(old_cancelled[1]))["status"] == "cancelled"
                actual_children = {root: await job_store.get_status(job_id) for root, (job_id, _) in children.items()}
                assert actual_children[slots[0].root_call_id]["status"] == "cancelled"
                assert actual_children[slots[1].root_call_id]["status"] == (
                    "queued" if compare_outcome == "compare_selected" else "cancelled"
                )
                assert all(child["created_by_user_id"] == state.owner for child in actual_children.values())
                persisted = {
                    part.id: part
                    for part in await ConversationService.get_conversation_parts(
                        owned_conversation.id,
                        include_replaced=True,
                    )
                }
                assert persisted[children[slots[0].root_call_id][1]].status == "cancelled"
                assert persisted[children[slots[1].root_call_id][1]].status == (
                    "queued" if compare_outcome == "compare_selected" else "cancelled"
                )
                actual_run = await ConversationService.get_run(run.id)
                assert actual_run is not None and actual_run.status == expected
                if legacy_source:
                    intent = (
                        actual_run.metadata["_writer_fence"]["response_stops"][slots[0].root_call_id]
                        if compare_outcome == "compare_selected"
                        else actual_run.metadata["retained_stop"]
                    )
                    assert intent == legacy_intent  # Direct worker reads legacy proof without rewriting it.
                    assert "started_at" not in intent
                elif compare_outcome == "compare_selected":
                    assert (
                        actual_run.metadata["_writer_fence"]["response_stops"][slots[0].root_call_id]["started_at"]
                        == response_started_at
                    )
                assert actual_run.metadata["_writer_fence"]["revoked_response_root_call_ids"] == (
                    [slots[0].root_call_id]
                    if compare_outcome == "compare_selected"
                    else list(lease.response_root_call_ids)
                )
        finally:
            await drain_background_tasks(timeout=30)
            # These exact IDs were created by this flow. Cleanup occurs only
            # after the real outcome assertions, without manufacturing proof.
            for job_id in {
                *recorded_stop_jobs,
                *(job_id for job_id, _ in children.values()),
                *([old_cancelled[1]] if old_cancelled is not None else []),
            }:
                await job_cancellation.mark_cancelled(job_id, reason="Compare fixture cleanup")
                await job_store.delete_job(job_id)
            if owned_conversation is not None:
                await ConversationStore(await get_database()).delete_conversation(owned_conversation.id)
            set_auth_principal(previous_principal)
        return
    if outcome.startswith("standalone"):
        previous_principal = get_auth_principal()
        call_id = RealTestDataFactory.create_unique_id("standalone-agent")
        owned_conversation = None
        observed_run = []

        async def observe_standalone_provider():
            lease = current_root_turn()
            assert lease is not None and lease.run_id is not None
            run = await ConversationService.get_run(lease.run_id)
            assert run is not None and run.status == "running" and run.message_id is None
            assert (run.conversation_id, run.root_call_id, run.user_id) == (
                owned_conversation.id,
                call_id,
                state.owner,
            )
            observed_run.append((run, lease))

        try:
            set_auth_principal(principal)
            with bound_scope_partition(state.partition):
                owned_conversation = await ConversationService.create_conversation(
                    owner_user_id=state.owner, agent_id=state.agent_id, title="Standalone ownership"
                )
                agent = await shared_registry.agent_registry_slot.value.get_agent_by_id(state.agent_id)
                assert agent is not None
                state.on_call[1] = observe_standalone_provider
                state.replies[:] = ["Actual standalone fixture result."]
                execution = agent.run(
                    input="Return the scripted fixture result.",
                    stream=False,
                    conversation_id=owned_conversation.id,
                    call_id=call_id,
                    user_id=(
                        canonical_test_user_id("unrelated-standalone-actor")
                        if outcome == "standalone_foreign_actor"
                        else state.owner
                    ),
                    parent_call_id="unowned-parent" if outcome == "standalone_unowned_nested" else None,
                    request_context=RuntimeContext(
                        memory_enabled=True,
                        agent_invocation_mode=AgentInvocationMode.DIRECT,
                        budget_context=principal.runtime_budget_context,
                    ),
                )
                if outcome != "standalone":
                    with pytest.raises(RootTurnAuthorityLost):
                        async for _event in execution:
                            pass
                    assert state.provider_calls == [] and observed_run == []
                else:
                    async for _event in execution:
                        pass
                    await drain_background_tasks(timeout=30)
                    assert len(observed_run) == 1
                    run, lease = observed_run[0]
                    settled = await ConversationService.get_run(run.id)
                    assert settled is not None and settled.status == "completed" and settled.message_id is None
                    assert lease.released
                    parts = await ConversationService.get_conversation_parts(owned_conversation.id)
                    assert any(
                        part.part_type == "agent_text" and "Actual standalone fixture result." in (part.content or "")
                        for part in parts
                    )
                    assert all(part.part_type != "user" for part in parts)
                async with (await get_database()).async_session_factory() as session:
                    assert await session.scalar(
                        sa.text("SELECT COUNT(*) FROM conversation_runs WHERE conversation_id=:id"),
                        {"id": owned_conversation.id},
                    ) == (1 if outcome == "standalone" else 0)
                    assert (
                        await session.scalar(
                            sa.text("SELECT owner_id FROM conversation_root_turn_leases WHERE conversation_id=:id"),
                            {"id": owned_conversation.id},
                        )
                        is None
                    )
        finally:
            await drain_background_tasks(timeout=30)
            if owned_conversation is not None:
                await ConversationStore(await get_database()).delete_conversation(owned_conversation.id)
            set_auth_principal(previous_principal)
        return
    actual_prepare = sub_agent_start_service.prepare_agent_chat_run
    observed = []
    error_rows_before_finalization = []

    async def observe_actual_preparation(**kwargs):
        lease = current_root_turn()
        assert lease is not None and lease.run_id is not None
        run = await ConversationService.get_run(lease.run_id)
        assert run is not None and run.status == "running"
        assert (run.conversation_id, run.root_call_id, run.user_id, run.message_id) == (
            kwargs["conversation_id"],
            kwargs["root_call_id"],
            state.owner,
            kwargs["message_id"],
        )
        observed.append((run, lease))
        if outcome == "owner_lost":
            await release_root_turn(lease.authority)  # real owner loss before actual preparation effects
        if outcome == "preparation_failure":
            raise RuntimeError("required preparation failed before model dispatch")
        return await actual_prepare(**kwargs)

    monkeypatch.setattr(sub_agent_start_service, "prepare_agent_chat_run", observe_actual_preparation)

    if outcome == "preparation_failure":
        actual_finalize = ConversationService.finalize_run

        async def observe_actual_finalization(run_id, **kwargs):
            run, lease = observed[0]
            assert run_id == run.id and kwargs["status"] == "failed"
            assert current_root_turn() is lease
            current = await ConversationService.get_run(run_id)
            assert current is not None and current.status == "running"
            parts = await ConversationService.get_conversation_parts(run.conversation_id, root_call_id=run.root_call_id)
            errors = [part for part in parts if part.part_type == "agent_text" and part.extra_metadata.get("is_error")]
            assert len(errors) == 1
            error = errors[0]
            assert error.call_id == run.root_call_id and error.parent_call_id is None
            assert error.extra_metadata["error_type"] == "RuntimeError"
            error_rows_before_finalization.append(error.id)
            return await actual_finalize(run_id, **kwargs)

        monkeypatch.setattr(ConversationService, "finalize_run", observe_actual_finalization)

    async def observe_actual_provider():
        lease = current_root_turn()
        assert len(observed) == 1 and lease is observed[0][1]
        assert lease.run_id == observed[0][0].id
        db = await get_database()
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    sa.text("SELECT owner_id FROM conversation_root_turn_leases WHERE conversation_id=:id"),
                    {"id": observed[0][0].conversation_id},
                )
                == lease.authority.owner_id
            )
            if outcome == "durable":
                admission = (
                    await session.execute(
                        sa.text(
                            "SELECT execution_started_at, drained_at FROM client_request_execution_admissions "
                            "WHERE conversation_id=:id AND root_call_id=:root"
                        ),
                        {"id": observed[0][0].conversation_id, "root": observed[0][0].root_call_id},
                    )
                ).one()
                assert admission.execution_started_at is not None and admission.drained_at is None

    state.on_call[1] = observe_actual_provider
    state.replies[:] = ["Actual direct fixture result."]
    request = SubAgentCallRequest(
        message="Return the scripted fixture result.",
        message_id=RealTestDataFactory.create_unique_id("direct-request"),
        stream=False,
        memory_policy={
            "archival_auto_recall": False,
            "conversation_auto_recall": False,
            "include_user_core": False,
            "include_agent_core": False,
        },
    )
    response = None
    try:
        # This principal has a verified empty path, so durable admission uses
        # a genuinely unpartitioned conversation rather than a fixture-only key.
        with bound_scope_partition(None if outcome == "durable" else state.partition):
            if outcome == "durable":
                client_call_id = RealTestDataFactory.create_unique_id("native-direct-client")
                prepared_scope = await prepare_client_request_scope(client_call_id)
                request = SubAgentCallRequest.model_validate(
                    {
                        **request.model_dump(),
                        "call_id": client_call_id,
                        "durable_cancellation": True,
                        "durable_cancellation_scope_id": prepared_scope.scope_id,
                    }
                )
            try:
                response = await direct_runs.run_sub_agent_directly(
                    request,
                    id=state.agent_id,
                    subagent_id=state.child_name,
                    current_user=principal,
                    credentials=None,
                )
            except HTTPException as exc:
                assert outcome in {"owner_lost", "preparation_failure"} and exc.status_code == 500
            assert len(observed) == 1, "Preparation must run only under the actual adopted owner"
            run, _lease = observed[0]
            await drain_background_tasks(timeout=30)
            settled = await ConversationService.get_run(run.id)
            assert settled is not None and settled.status == (
                "failed" if outcome in {"owner_lost", "preparation_failure"} else "completed"
            )
            parts = await ConversationService.get_conversation_parts(run.conversation_id, root_call_id=run.root_call_id)
            generated = [
                part for part in parts if part.part_type in {"agent_text", "agent_reasoning", "sub_agent_response"}
            ]
            if outcome == "owner_lost":
                assert state.provider_calls == []
                assert generated == []
                assert "RootTurnAuthorityLost" in json.dumps(settled.error_info)
            elif outcome == "preparation_failure":
                assert response is None and state.provider_calls == []
                assert len(error_rows_before_finalization) == 1
                assert [part.id for part in generated] == error_rows_before_finalization
                assert settled.error_info is not None and settled.error_info["error_type"] == "RuntimeError"
            else:
                assert response is not None and state.provider_calls
                assert any(
                    part.part_type == "agent_text" and "Actual direct fixture result." in (part.content or "")
                    for part in generated
                )
            db = await get_database()
            if outcome == "duplicate_accepted":
                calls_before = len(state.provider_calls)
                replay = await direct_runs.run_sub_agent_directly(
                    request.model_copy(update={"conversation_id": run.conversation_id}),
                    id=state.agent_id,
                    subagent_id=state.child_name,
                    current_user=principal,
                    credentials=None,
                )
                assert replay["already_processed"] is True
                assert len(state.provider_calls) == calls_before and len(observed) == 1
            async with db.async_session_factory() as session:
                assert (
                    await session.scalar(
                        sa.text("SELECT COUNT(*) FROM conversation_runs WHERE conversation_id=:id"),
                        {"id": run.conversation_id},
                    )
                    == 1
                )
                assert (
                    await session.scalar(
                        sa.text(
                            "SELECT COUNT(*) FROM conversation_parts WHERE conversation_id=:id AND part_type='user'"
                        ),
                        {"id": run.conversation_id},
                    )
                    == 1
                )
                assert (
                    await session.scalar(
                        sa.text("SELECT owner_id FROM conversation_root_turn_leases WHERE conversation_id=:id"),
                        {"id": run.conversation_id},
                    )
                    is None
                )
                if outcome == "durable":
                    admission = (
                        await session.execute(
                            sa.text(
                                "SELECT execution_started_at, drained_at FROM client_request_execution_admissions "
                                "WHERE conversation_id=:id AND root_call_id=:root"
                            ),
                            {"id": run.conversation_id, "root": run.root_call_id},
                        )
                    ).one()
                    assert admission.execution_started_at is not None and admission.drained_at is not None
            if outcome == "durable":
                assert await wait_for_call_inactive(run.root_call_id, timeout=0, require_visibility=True)
    finally:
        await drain_background_tasks(timeout=30)
        if observed:
            await ConversationStore(await get_database()).delete_conversation(observed[0][0].conversation_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["answered", "skipped", "cancelled"])
async def test_closing_a_question_clears_its_reply_marker(run_row, outcome: str) -> None:
    run_id, conversation_id = run_row
    other_run = await ConversationService.create_run(conversation_id=conversation_id, user_id=_TEST_USER_ID)
    question_id = RealTestDataFactory.create_unique_id("question")
    other_question_id = RealTestDataFactory.create_unique_id("other-question")
    call_id = RealTestDataFactory.create_unique_id("question-call")
    goal = await ConversationService.create_marker(
        conversation_id=conversation_id,
        kind="needs_reply",
        source_type="goal",
        source_id=RealTestDataFactory.create_unique_id("goal"),
        value={"run_id": run_id},
    )

    async def project(event: Event, target_run_id: str) -> None:
        await record_conversation_run_event_markers(
            event=event, conversation_id=conversation_id, user_id=_TEST_USER_ID, run_id=target_run_id
        )

    async def active_sources() -> set[str | None]:
        markers = await ConversationService.list_markers(
            conversation_id, user_id=_TEST_USER_ID, kind="needs_reply", state="active"
        )
        return {marker.source_id for marker in markers}

    required = Event(EventType.QUESTION_REQUIRED, call_id=call_id, content={"id": question_id}, seq=1)
    await project(required, run_id)
    await project(
        Event(EventType.QUESTION_REQUIRED, call_id=call_id, content={"id": other_question_id}, seq=1), other_run.id
    )
    assert await active_sources() == {question_id, other_question_id, goal.source_id}

    if outcome == "cancelled":
        await ConversationService.finalize_run(run_id, status="cancelled")
    else:
        await project(
            Event(
                EventType.QUESTION_ANSWERED,
                call_id=call_id,
                content={"id": question_id, "answers": {} if outcome == "skipped" else {"day": "monday"}},
                seq=2,
            ),
            run_id,
        )

    assert await active_sources() == {other_question_id, goal.source_id}
    if outcome == "cancelled":
        await project(required, run_id)
        assert await active_sources() == {other_question_id, goal.source_id}


@pytest.mark.asyncio
async def test_marker_repair_keeps_questions_from_live_runs(run_row) -> None:
    run_id, conversation_id = run_row
    other_run = await ConversationService.create_run(
        conversation_id=conversation_id, user_id=_TEST_USER_ID, status="waiting_for_user"
    )
    await ConversationService.finalize_run(run_id, status="cancelled")
    stale_question = await ConversationService.create_marker(
        conversation_id=conversation_id,
        kind="needs_reply",
        source_type="question_request",
        source_id=RealTestDataFactory.create_unique_id("question"),
        value={"run_id": run_id},
    )
    live_question = await ConversationService.create_marker(
        conversation_id=conversation_id,
        kind="needs_reply",
        source_type="question_request",
        source_id=RealTestDataFactory.create_unique_id("question"),
        value={"run_id": other_run.id},
    )
    migration = import_module("agentflow_core.migrations.versions.0392_repair_stopped_question_markers")

    def apply_repair(session: Session) -> None:
        with Operations.context(MigrationContext.configure(session.connection())):
            migration.upgrade()

    db = await get_database()
    async with db.async_session_factory() as session:
        await session.run_sync(apply_repair)
        await session.commit()

    active = await ConversationService.list_markers(
        conversation_id, user_id=_TEST_USER_ID, kind="needs_reply", state="active"
    )
    assert [marker.id for marker in active] == [live_question.id]
    resolved = await ConversationService.get_marker(stale_question.id)
    assert resolved is not None
    assert resolved.state == "resolved"
    assert resolved.resolved_at == resolved.updated_at
    assert resolved.updated_at >= stale_question.updated_at
