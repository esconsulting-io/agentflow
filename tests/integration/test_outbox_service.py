"""Integration tests for the persistence outbox.

Exercises the end-to-end contract against a real tenant Postgres:
- ``enqueue_outbox`` writes a durable row and returns its id.
- Inline apply deletes the row on success; the worker never sees it.
- Handler failure parks the row with ``attempts+1`` and a backoff, so a
  transient error can't permanently lose the write.
- ``drain_outbox`` claims ready rows with ``FOR UPDATE SKIP LOCKED``,
  applies each handler, and deletes successes / parks failures.
- Unknown handler names are parked with a long backoff so they don't
  churn the worker loop.

Skipped when ``DATABASE_URL`` isn't configured — local dev without a
tenant Postgres can't exercise the claim-based path realistically.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa

from framework.agents.child_message_wake_jobs import child_message_wake_job_id
from framework.conversation_part_store import ConversationPartStore
from framework.database.base import ConversationPartData
from framework.database.connection import get_current_tenant, get_database, set_current_tenant, tenant_context
from framework.database.conversation_part_read_store import ConversationPartReadStore
from framework.database.migration_models import Agent, Conversation
from framework.database.outbox_contract import (
    HANDLER_RECORD_LLM_USAGE,
    HANDLER_TRIGGER_CHILD_MESSAGE_WAKE,
    TerminalOutboxError,
)
from framework.execution.runtime_partition import current_personal_scope_partition, current_runtime_scope_partition
from framework.outbox_service import (
    _handlers,
    drain_outbox,
    enqueue_outbox,
    get_outbox_queue_depth,
    register_outbox_handler,
)
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.fixtures.principals import canonical_test_user_id
from tests.utils.response_replacement import mark_conversation_parts_replaced_by_root_call_ids

pytestmark = [
    pytest.mark.integration,
]


@pytest.fixture(autouse=True)
def _owned_tenant_context(owned_tenant):
    set_current_tenant(owned_tenant)
    try:
        yield
    finally:
        set_current_tenant(None)


@pytest.fixture(autouse=True)
async def _cleanup_table(_owned_tenant_context):
    """Truncate the outbox before and after each test for isolation."""
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM persistence_outbox"))
        await session.commit()
    yield
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM persistence_outbox"))
        await session.commit()


@pytest.fixture(autouse=True)
def _isolate_handler_registry():
    """Snapshot + restore the handler registry so test handlers don't leak.

    The outbox_handlers module registers three production handlers at
    import time; test-local handlers get added on top for specific
    scenarios. Restore between tests.
    """
    saved = dict(_handlers)
    yield
    _handlers.clear()
    _handlers.update(saved)


async def _count_outbox_rows() -> int:
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(sa.text("SELECT COUNT(*) FROM persistence_outbox"))
        return int(result.scalar_one())


async def _get_row(outbox_id: str) -> dict | None:
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                "SELECT id, handler, payload, attempts, state, last_error, next_retry_at "
                "FROM persistence_outbox WHERE id = CAST(:id AS uuid)"
            ),
            {"id": outbox_id},
        )
        row = result.mappings().first()
        return dict(row) if row else None


class TestEnqueue:
    @pytest.mark.asyncio
    async def test_unknown_handler_rejected_at_enqueue(self):
        with pytest.raises(ValueError, match="Unknown outbox handler"):
            await enqueue_outbox("definitely_not_registered", {"x": 1}, apply_inline=False)
        assert await _count_outbox_rows() == 0

    @pytest.mark.asyncio
    async def test_inline_apply_deletes_on_success(self):
        calls: list[dict] = []

        async def _test_handler(payload: dict) -> None:
            calls.append(payload)

        register_outbox_handler("test_inline_success", _test_handler)

        await enqueue_outbox("test_inline_success", {"value": 42}, apply_inline=True)

        # Inline apply runs via fire_and_forget; wait for it.
        for _ in range(50):
            await asyncio.sleep(0.05)
            if await _count_outbox_rows() == 0:
                break
        assert await _count_outbox_rows() == 0, "Inline apply should delete the row"
        assert calls == [{"value": 42}], "Handler should have been called exactly once"

    @pytest.mark.asyncio
    async def test_inline_apply_uses_stored_handler_and_payload(self):
        from framework.outbox_service import _apply_with_claim

        applied = []

        async def stored_handler(payload: dict) -> None:
            applied.append(payload)

        async def caller_handler(_payload: dict) -> None:
            raise AssertionError("Scheduling arguments cannot change durable dispatch")

        register_outbox_handler("test_stored_dispatch", stored_handler)
        register_outbox_handler("test_callback_dispatch", caller_handler)
        row_id = await enqueue_outbox("test_stored_dispatch", {"value": 42}, apply_inline=False)
        await _apply_with_claim(row_id, "test_callback_dispatch", {"value": 999})
        assert applied == [{"value": 42}]
        assert await _get_row(row_id) is None

    @pytest.mark.asyncio
    async def test_apply_inline_false_leaves_row_for_worker(self):
        async def _never_called(payload: dict) -> None:
            raise AssertionError("Handler should not be called when apply_inline=False")

        register_outbox_handler("test_deferred", _never_called)

        outbox_id = await enqueue_outbox("test_deferred", {"k": "v"}, apply_inline=False)

        # Give inline apply a chance to NOT run.
        await asyncio.sleep(0.3)
        row = await _get_row(outbox_id)
        assert row is not None, "Row must persist when inline apply is disabled"
        assert row["handler"] == "test_deferred"


class TestInlineApplyFailure:
    @pytest.mark.asyncio
    async def test_inline_apply_failure_parks_row_with_backoff(self):
        attempts_seen: list[int] = []

        async def _always_fails(payload: dict) -> None:
            attempts_seen.append(1)
            raise RuntimeError("simulated handler error")

        register_outbox_handler("test_fails", _always_fails)

        outbox_id = await enqueue_outbox("test_fails", {"trigger": "error"}, apply_inline=True)

        # Wait for the inline apply to run, fail, and park the row.
        for _ in range(50):
            await asyncio.sleep(0.05)
            row = await _get_row(outbox_id)
            if row and row["attempts"] > 0:
                break

        row = await _get_row(outbox_id)
        assert row is not None, "Row must persist after handler failure"
        assert row["attempts"] == 1, f"attempts should increment to 1, got {row['attempts']}"
        assert row["last_error"] and "simulated handler error" in row["last_error"]


class TestDrainOutbox:
    @pytest.mark.asyncio
    async def test_slow_llm_reconciliation_does_not_block_unrelated_rows(self):
        reconciliation_started = asyncio.Event()
        allow_reconciliation_to_finish = asyncio.Event()
        sessions_seen: list[object | None] = []
        unrelated_applied = asyncio.Event()

        async def _slow_llm_handler(_payload: dict, *, session=None) -> None:
            sessions_seen.append(session)
            reconciliation_started.set()
            await allow_reconciliation_to_finish.wait()

        async def _unrelated_handler(_payload: dict) -> None:
            unrelated_applied.set()

        _handlers[HANDLER_RECORD_LLM_USAGE] = _slow_llm_handler
        register_outbox_handler("test_unrelated_during_reconciliation", _unrelated_handler)

        llm_payload = {
            "usage_event_key": "usage_slow_reconciliation",
            "created_at": "2026-08-21T12:00:00+00:00",
            "tenant_name": os.getenv("TENANT", "contoso"),
            "provider": "openrouter",
            "model_name": "openrouter/poolside/laguna-s-2.1",
            "pricing_version": "lease-concurrency-test",
            "success": True,
        }
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("INSERT INTO persistence_outbox (handler, payload) VALUES (:handler, CAST(:payload AS jsonb))"),
                {"handler": HANDLER_RECORD_LLM_USAGE, "payload": json.dumps(llm_payload)},
            )
            await session.commit()
        await enqueue_outbox(
            "test_unrelated_during_reconciliation",
            {"kind": "unrelated"},
            apply_inline=False,
        )

        slow_drain = asyncio.create_task(drain_outbox(limit=1))
        await asyncio.wait_for(reconciliation_started.wait(), timeout=2)

        assert sessions_seen == [None]
        assert await drain_outbox(limit=1) == 1
        assert unrelated_applied.is_set()
        assert not slow_drain.done()

        allow_reconciliation_to_finish.set()
        assert await asyncio.wait_for(slow_drain, timeout=2) == 1
        assert await _count_outbox_rows() == 0

    @pytest.mark.asyncio
    async def test_terminal_handler_failure_is_parked_once_for_operator_visibility(self):
        calls = 0

        async def _terminal_handler(_payload: dict) -> None:
            nonlocal calls
            calls += 1
            raise TerminalOutboxError("exact rate-card snapshot is corrupt")

        register_outbox_handler("test_terminal", _terminal_handler)
        outbox_id = await enqueue_outbox("test_terminal", {"request": "broken"}, apply_inline=False)

        assert await drain_outbox(limit=10) == 0
        row = await _get_row(outbox_id)
        assert row is not None
        assert row["attempts"] == 1
        assert row["state"] == "terminal"
        assert row["last_error"] == "exact rate-card snapshot is corrupt"
        assert row["next_retry_at"].year == 9999
        assert (await get_outbox_queue_depth())["terminal"] == 1

        assert await drain_outbox(limit=10) == 0
        assert calls == 1

    @pytest.mark.asyncio
    async def test_drain_applies_pending_rows(self):
        applied: list[dict] = []

        async def _drain_handler(payload: dict) -> None:
            applied.append(payload)

        register_outbox_handler("test_drain", _drain_handler)

        # Enqueue three rows with apply_inline=False so the worker path is exercised.
        for i in range(3):
            await enqueue_outbox("test_drain", {"i": i}, apply_inline=False)
        assert await _count_outbox_rows() == 3

        processed = await drain_outbox(limit=10)
        assert processed == 3
        assert await _count_outbox_rows() == 0
        assert sorted(a["i"] for a in applied) == [0, 1, 2]

    @pytest.mark.asyncio
    async def test_drain_skips_unknown_handler_with_backoff(self):
        # Enqueue a row that references a handler, then unregister the handler
        # (simulating a rolling deploy where the new code rolled back the
        # handler but older enqueues are still pending).
        async def _temporary(payload: dict) -> None:
            pass

        register_outbox_handler("test_ghost", _temporary)
        outbox_id = await enqueue_outbox("test_ghost", {"x": 1}, apply_inline=False)
        _handlers.pop("test_ghost", None)

        processed = await drain_outbox(limit=10)
        # Unknown handler isn't counted as a success, and the row remains
        # (parked with a long backoff) so operators can see it.
        assert processed == 0
        row = await _get_row(outbox_id)
        assert row is not None, "Unknown-handler row should persist for operator visibility"
        assert row["last_error"] and "unknown handler" in row["last_error"]
        assert row["attempts"] == 1

    @pytest.mark.asyncio
    async def test_drain_respects_next_retry_at(self):
        """A row whose ``next_retry_at`` is in the future is invisible to the worker."""

        async def _never(payload: dict) -> None:
            raise AssertionError("Handler should not run for a future next_retry_at row")

        register_outbox_handler("test_future", _never)

        # Manually insert a row with next_retry_at 10 minutes in the future.
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    "INSERT INTO persistence_outbox (handler, payload, next_retry_at) "
                    "VALUES (:h, CAST(:p AS jsonb), NOW() + INTERVAL '10 minutes')"
                ),
                {"h": "test_future", "p": json.dumps({"x": 1})},
            )
            await session.commit()

        processed = await drain_outbox(limit=10)
        assert processed == 0
        assert await _count_outbox_rows() == 1

    @pytest.mark.asyncio
    async def test_drain_empty_returns_zero(self):
        processed = await drain_outbox(limit=10)
        assert processed == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope_partition_key", [None, "scope:v1:sha256:" + "a" * 64], ids=["legacy", "scoped"])
    async def test_legacy_child_message_wake_drains_into_a_part_id_only_job(self, monkeypatch, scope_partition_key):
        """Fails if an intent persisted with message text and seq is lost, copies the text into its job,
        or runs its wake outside the conversation's durable partition."""
        from framework import outbox_service
        from framework.agents import child_message_wake_jobs
        from framework.budget.providers import tenant_budget_context
        from framework.workers.agent_jobs import process_async_job
        from framework.workers.batch_worker import _request_payload_from_job

        def _capture_post_commit(coro, **_kwargs):
            coro.close()

        monkeypatch.setattr(outbox_service, "fire_and_forget", _capture_post_commit)

        child_call_id = f"call_outbox_{uuid4().hex}"
        child_job_id = f"sub_agent_{child_call_id}"
        conversation_id = f"conv_outbox_{uuid4().hex}"
        agent_id = f"agent_outbox_{uuid4().hex}"
        seq = 424242
        payload = {
            "user_id": canonical_test_user_id("auth0|outbox-integration"),
            "job_id": child_job_id,
            "conversation_id": conversation_id,
            "sub_agent_name": "ResearchAgent",
            "child_call_id": child_call_id,
            "message": "Need a decision.",
            "wants_reply": True,
            "seq": seq,
            "model_policy_overlay": None,
            "runtime_scope_snapshot": None,
            "budget_context": tenant_budget_context(os.environ["TENANT"]).model_dump(mode="json", by_alias=True),
        }
        message_part_id = f"child_message_{uuid4().hex}"
        try:
            db = await get_database()
            async with db.async_session_factory() as session:
                session.add(Agent(id=agent_id, name=agent_id))
                await session.flush()
                session.add(
                    Conversation(
                        id=conversation_id,
                        origin_type="user_chat",
                        owner_user_id=payload["user_id"],
                        agent_id=agent_id,
                        scope_partition_key=scope_partition_key,
                    )
                )
                await session.commit()
            await insert_historical_conversation_parts(
                ConversationPartData(
                    id=message_part_id,
                    conversation_id=conversation_id,
                    part_type="agent_text",
                    seq=seq,
                    content="Need a decision.",
                    call_id=child_call_id,
                    parent_call_id=child_call_id,
                    status="completed",
                    extra_metadata={"message_kind": "child_agent_message", "message_mode": "send_and_wait"},
                )
            )
            await enqueue_outbox(HANDLER_TRIGGER_CHILD_MESSAGE_WAKE, payload, apply_inline=False)

            assert await drain_outbox(limit=1) == 1
            assert await _count_outbox_rows() == 0

            wake_job_id = child_message_wake_job_id(child_job_id=child_job_id, message_part_id=message_part_id)
            async with db.async_session_factory() as session:
                row = (
                    (
                        await session.execute(
                            sa.text("SELECT status, metadata FROM batch_jobs WHERE id = :job_id"),
                            {"job_id": wake_job_id},
                        )
                    )
                    .mappings()
                    .one()
                )
            assert row["status"] == "queued"
            assert row["metadata"]["operation"] == "child_message_wake"
            assert row["metadata"]["config"] == {
                "background_auth_mode": "internal_proxy",
                "conversation_id": conversation_id,
                "child_job_id": child_job_id,
                "message_part_id": message_part_id,
            }

            async def _wake_parent_in_conversation_partition(*_args, **_kwargs):
                assert current_runtime_scope_partition() == scope_partition_key
                assert current_personal_scope_partition() == scope_partition_key
                return "completed"

            monkeypatch.setattr("config.settings.settings.RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
            wake_parent = AsyncMock(side_effect=_wake_parent_in_conversation_partition)
            monkeypatch.setattr(child_message_wake_jobs, "wake_parent_with_child_message", wake_parent)
            # The batch worker runs each job inside its tick's tenant_context; the job clears context on exit.
            async with tenant_context(get_current_tenant()):
                await process_async_job(
                    wake_job_id,
                    request_payload=_request_payload_from_job(
                        {"request_payload": {"operation": row["metadata"]["operation"], **row["metadata"]["config"]}},
                        row["metadata"],
                    ),
                    tenant_id=get_current_tenant(),
                    user_id=payload["user_id"],
                )
            assert current_runtime_scope_partition() is None
            wake_parent.assert_awaited_once()
            async with db.async_session_factory() as session:
                completed_status = await session.scalar(
                    sa.text("SELECT status FROM batch_jobs WHERE id = :job_id"), {"job_id": wake_job_id}
                )
            assert completed_status == "completed"
        finally:
            db = await get_database()
            async with db.async_session_factory() as session:
                await session.execute(
                    sa.text("DELETE FROM batch_jobs WHERE metadata->'config'->>'conversation_id' = :cid"),
                    {"cid": conversation_id},
                )
                await session.execute(sa.delete(Conversation).where(Conversation.id == conversation_id))
                await session.execute(sa.delete(Agent).where(Agent.id == agent_id))
                await session.commit()


class TestHandlerRegistry:
    def test_registering_different_function_same_name_raises(self):
        async def _one(payload: dict) -> None:
            pass

        async def _two(payload: dict) -> None:
            pass

        register_outbox_handler("test_conflict", _one)
        with pytest.raises(ValueError, match="already registered"):
            register_outbox_handler("test_conflict", _two)

    def test_registering_same_function_twice_is_noop(self):
        async def _same(payload: dict) -> None:
            pass

        register_outbox_handler("test_reregister", _same)
        # Re-registering the same function is safe — tests can import the
        # handler module twice without the registry fighting them.
        register_outbox_handler("test_reregister", _same)
        assert _handlers["test_reregister"] is _same


@pytest.fixture
def protected_writer():
    """The actual nullable-message execution run; never seed private authority JSON."""
    from framework.conversation_management.conversation_service import ConversationService
    from framework.execution.root_turn import hold_root_turn
    from framework.execution.root_turn_authority import bind_root_turn

    @asynccontextmanager
    async def opened():
        user_id = canonical_test_user_id("auth0|protected-outbox")
        conversation = await ConversationService.create_conversation(owner_user_id=user_id, title="Protected outbox")
        call_id = f"root_outbox_{uuid4().hex}"
        run = await ConversationService.create_run(
            conversation_id=conversation.id,
            root_call_id=call_id,
            message_id=None,
            user_id=user_id,
        )
        async with hold_root_turn(
            tenant_id=get_current_tenant(), conversation_id=conversation.id, run_id=run.id
        ) as lease:
            with bind_root_turn(lease):
                yield SimpleNamespace(
                    conversation_id=conversation.id,
                    call_id=call_id,
                    root_call_id=call_id,
                    run_id=run.id,
                    user_id=user_id,
                )

    return opened


async def _queue_protected_intent(writer, kind, monkeypatch, *, seq=1):
    from framework import outbox_service, request_capture
    from framework.database.outbox_contract import HANDLER_RECORD_LLM_REQUEST_SNAPSHOT
    from framework.execution.recording import ExecutionService
    from framework.execution_contract import (
        HANDLER_COMPLETE_EXECUTION_PART,
        HANDLER_RECORD_AGENT_REASONING_SEGMENT,
        HANDLER_RECORD_AGENT_TEXT_SEGMENT,
    )

    def retain_durable_row(coro, **_kwargs):
        coro.close()
        return asyncio.create_task(asyncio.sleep(0))

    monkeypatch.setattr(outbox_service, "fire_and_forget", retain_durable_row)
    if kind == "snapshot":
        monkeypatch.setattr(request_capture, "LLM_REQUEST_SNAPSHOT_ENABLED", True)
        key = f"snapshot_outbox_{uuid4().hex}"
        captured = await request_capture.record_llm_request_snapshot(
            tenant_id=get_current_tenant(),
            context=writer,
            usage_event_key=key,
            messages=[{"role": "system", "content": "Actual protected context"}],
            tools=None,
            params={"model": "openai/gpt-5.4"},
        )
        assert captured is True
        db = await get_database()
        async with db.async_session_factory() as session:
            row_id = await session.scalar(
                sa.text("SELECT id FROM persistence_outbox WHERE handler=:handler"),
                {"handler": HANDLER_RECORD_LLM_REQUEST_SNAPSHOT},
            )
        assert row_id is not None
        return str(row_id), key
    part_id = f"part_outbox_{uuid4().hex}"
    if kind == "execution_part":
        call_id = f"child_outbox_{uuid4().hex}"
        request = await ExecutionService.start_execution_part(
            call_id=call_id,
            conversation_id=writer.conversation_id,
            tool_name="DefaultSubAgent",
            part_type="sub_agent_request",
            input_data={"task": "Owned child work"},
            parent_call_id=writer.call_id,
            root_call_id=writer.call_id,
            seq=0,
        )
        from app.endpoints.direct_runs import _complete_direct_tool_execution_part
        from framework.utils.datetime_utils import utc_now_aware
        from tests.fixtures.principals import set_full_context_fixture

        set_full_context_fixture(None, get_current_tenant(), writer.user_id)
        await _complete_direct_tool_execution_part(
            conversation_id=writer.conversation_id,
            call_id=call_id,
            result={"partial": "Completed evidence"},
            status="failed",
            error_info={"type": "fixture_failure", "message": "Child failed"},
            completed_at=utc_now_aware(),
            is_sub_agent=True,
        )
        async with (await get_database()).async_session_factory() as session:
            row_id = await session.scalar(
                sa.text(
                    "SELECT id FROM persistence_outbox WHERE handler=:handler "
                    "AND payload->'intent'->>'part_id'=:part_id"
                ),
                {"handler": HANDLER_COMPLETE_EXECUTION_PART, "part_id": request.id},
            )
        assert row_id is not None
        return str(row_id), request.id
    handler = HANDLER_RECORD_AGENT_TEXT_SEGMENT if kind == "text" else HANDLER_RECORD_AGENT_REASONING_SEGMENT
    payload = {
        "conversation_id": writer.conversation_id,
        "call_id": writer.call_id,
        "root_call_id": writer.root_call_id,
        "part_id": part_id,
        "content": "Owned delayed output",
        "seq": seq,
    }
    return await enqueue_outbox(handler, payload, apply_inline=False), part_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("producer", "kind", "outcome"),
    [
        pytest.param(producer, kind, outcome, id=f"{outcome}-{producer}-{kind}")
        for outcome in ("completed", "failed")
        for producer, kind in (
            ("root", "text"),
            ("root", "reasoning"),
            ("root", "execution_part"),
            ("root", "snapshot"),
            ("claimed", "text"),
        )
    ]
    + [
        pytest.param("claimed", "text", outcome, id=f"{outcome}-claimed-text")
        for outcome in ("unexpected", "save_failed")
    ],
)
async def test_protected_intent_survives_its_real_normal_settlement(
    protected_writer, monkeypatch, producer, kind, outcome
):
    from framework.conversation_management.conversation_service import ConversationService
    from framework.execution_contract import build_execution_part_id, build_execution_response_part_id

    terminal_outcome = "failed" if outcome == "unexpected" else outcome
    if producer == "root":
        async with protected_writer() as writer:
            row_id, target = await _queue_protected_intent(writer, kind, monkeypatch)
            await ConversationService.finalize_run(writer.run_id, status=outcome)
    else:
        from framework.batch.job_store import BatchJobDeletionConflict, create_job, delete_job, get_job
        from framework.cancellation import wait_for_call_inactive
        from framework.context.call_registration import register_call
        from framework.database.job_control.job_claim import BatchJobOwnership, current_job_claim, job_claim_scope
        from framework.database.job_control.job_identity import sub_agent_async_job_id
        from framework.database.job_control.root_turn_authority import current_root_turn
        from framework.execution.recording import ExecutionService
        from framework.job_admission import JobMetadata
        from framework.models.executable import Event, EventType
        from framework.workers.background_execution import _execute_background_job
        from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture

        async with protected_writer() as root:
            inherited_root_lease = current_root_turn()
            assert inherited_root_lease is not None
            call_id = f"claimed_outbox_{uuid4().hex}"
            writer = SimpleNamespace(
                conversation_id=root.conversation_id,
                call_id=call_id,
                root_call_id=root.call_id,
                run_id=root.run_id,
                user_id=root.user_id,
            )
            await ExecutionService.start_execution_part(
                call_id=call_id,
                conversation_id=root.conversation_id,
                tool_name="DefaultSubAgent",
                part_type="sub_agent_request",
                input_data={"task": "Owned deferred output"},
                parent_call_id=root.call_id,
                root_call_id=root.call_id,
                seq=0,
                status="queued",
            )
            job_id = sub_agent_async_job_id(root.conversation_id, call_id)
            assert (
                await create_job(
                    job_id,
                    root.user_id,
                    [{"input": "Owned deferred output"}],
                    JobMetadata(
                        operation="sub_agent_async",
                        config={
                            "conversation_id": root.conversation_id,
                            "tool_call_id": call_id,
                            "tool_name": "DefaultSubAgent",
                            "root_call_id": root.call_id,
                            "parent_call_id": root.call_id,
                        },
                    ),
                )
                is None
            )
            tenant_id = get_current_tenant()
            principal = authenticated_principal_fixture(user_id=writer.user_id, tenant_name=tenant_id)
            claim_ready: asyncio.Future[BatchJobOwnership] = asyncio.get_running_loop().create_future()

            async def produce_output():
                from framework.models.executable import reserve_owned_seq_block

                set_full_context_fixture(None, tenant_id, writer.user_id, auth_principal=principal)
                # Inherit the genuine lease while live, without rebinding it after release.
                assert current_root_turn() is inherited_root_lease
                ownership = await claim_ready
                with job_claim_scope(ownership):
                    initial_seq, _ = await reserve_owned_seq_block(writer.conversation_id)
                    return await _queue_protected_intent(writer, "text", monkeypatch, seq=initial_seq)

            producer_task = asyncio.create_task(produce_output())
            try:
                await ConversationService.finalize_run(root.run_id, status="completed")
            except BaseException:
                producer_task.cancel()
                with suppress(asyncio.CancelledError):
                    await producer_task
                raise
        emitted = []
        producer_closed = asyncio.Event()

        async def runner():
            try:
                ownership = current_job_claim()
                assert ownership is not None
                claim_ready.set_result(ownership)
                # The actual worker stays claim-bound and live until this inherited producer drains.
                emitted.append(await producer_task)
                if outcome == "unexpected":
                    raise LookupError("Provider failed with api_key=sk-owned-secret")
                yield Event(
                    type=EventType.END if outcome in {"completed", "save_failed"} else EventType.ERROR,
                    call_id=call_id,
                    content={"result": {"ok": True, "terminal_outcome": "not_a_contract_value"}}
                    if outcome in {"completed", "save_failed"}
                    else {"error_type": "OwnedProducerFailure", "error_message": "Ordinary child failure"},
                )
            finally:
                producer_closed.set()

        async def run_owned_child():
            set_full_context_fixture(None, tenant_id, writer.user_id, auth_principal=principal)
            token = await register_call(job_id, tenant=tenant_id, user_id=writer.user_id)
            await _execute_background_job(
                job_id=job_id,
                runner=runner(),
                role="sub-agent",
                tool_call_id=call_id,
                tool_name="DefaultSubAgent",
                conversation_id=writer.conversation_id,
                root_call_id=writer.root_call_id,
                cancellation_token=token,
                timeout_seconds=10,
            )

        if outcome == "save_failed":
            from framework.workers import background_execution as processor

            save_results = processor.save_results

            async def unavailable_result_store(ownership, results):
                if ownership.job_id == job_id:
                    raise TimeoutError("Result persistence is unavailable")
                return await save_results(ownership, results)

            monkeypatch.setattr(processor, "save_results", unavailable_result_store)
        try:
            if outcome == "save_failed":
                with pytest.raises(TimeoutError, match="Result persistence is unavailable"):
                    await asyncio.create_task(run_owned_child())
            else:
                await asyncio.create_task(run_owned_child())
        finally:
            producer_task.cancel()
            with suppress(asyncio.CancelledError):
                await producer_task
        assert producer_closed.is_set()
        assert await wait_for_call_inactive(job_id, timeout=0)
        row_id, target = emitted[0]
        settled = await get_job(job_id)
        if outcome == "save_failed":
            from framework.batch.job_store import get_results

            assert settled["status"] == "processing" and settled["lease_expires_at"] is not None
            (phase,) = settled["metadata"]["_writer_intents"].values()
            assert phase["sealed"] is False and phase["outbox_ids"] == [row_id]
            (item,) = await get_results(job_id, limit=1)
            assert item["status"] == "pending" and item["result"] is None and item["error"] is None
            assert (
                await ConversationPartReadStore(await get_database()).get_conversation_part(
                    build_execution_response_part_id(build_execution_part_id(writer.conversation_id, call_id))
                )
                is None
            )
            return  # The existing stale-claim owner, not terminal finalization, owns recovery.
        assert settled["status"] == terminal_outcome and settled["lease_expires_at"] is None
        assert settled["metadata"]["operation"] == "sub_agent_async"
        assert "operation" not in settled["metadata"]["config"]
        intent_row = await _get_row(row_id)
        assert intent_row is not None
        assert intent_row["payload"]["writer"]["job_id"] == job_id
        assert intent_row["payload"]["writer"]["job_request_call_id"] == call_id
        (phase,) = settled["metadata"]["_writer_intents"].values()
        assert phase["sealed"] is True and phase["outcome"] == terminal_outcome
        assert phase["outbox_ids"] == [row_id]
        with pytest.raises(BatchJobDeletionConflict):
            await delete_job(job_id)
        assert (await get_job(job_id))["metadata"]["_writer_intents"] == settled["metadata"]["_writer_intents"]
        response = await ConversationPartReadStore(await get_database()).get_conversation_part(
            build_execution_response_part_id(build_execution_part_id(writer.conversation_id, call_id))
        )
        assert response is not None and response.status == terminal_outcome
        assert "terminal_outcome" not in response.extra_metadata
        if outcome == "unexpected":
            from framework.batch.job_store import get_results

            expected_error = {"error_type": "LookupError", "error_message": "Provider failed with api_key=[REDACTED]"}
            assert response.output_data == expected_error
            (item,) = await get_results(job_id, limit=1)
            assert item["status"] == "failed" and item["result"] is None
            assert item["error"] == expected_error["error_message"]
            assert settled["error"] == str(expected_error)
        if outcome == "completed":
            assert response.output_data == {"ok": True, "terminal_outcome": "not_a_contract_value"}
        else:
            from framework.batch.job_store import reset_failed_job_to_queued

            assert await reset_failed_job_to_queued(
                job_id=job_id,
                user_id=writer.user_id,
                items=[{"input": "Retried owned work"}],
                metadata=JobMetadata(
                    operation="sub_agent_async",
                    config={
                        "conversation_id": writer.conversation_id,
                        "tool_call_id": call_id,
                        "root_call_id": writer.root_call_id,
                        "parent_call_id": writer.root_call_id,
                    },
                ),
            )
            assert (await get_job(job_id))["metadata"]["_writer_intents"] == settled["metadata"]["_writer_intents"]
        from app.endpoints.batches import _public_metadata

        assert "_writer_intents" not in _public_metadata((await get_job(job_id))["metadata"])
    if (producer, kind, outcome) == ("claimed", "text", "completed"):
        from fastapi import Request

        from app.endpoints.conversation_changes import conversation_change_events, conversation_revision
        from app.endpoints.conversations import get_conversation_timeline
        from framework.conversations.access_control_service import require_conversation_access
        from framework.database.conversation_stream_notifications import capture_conversation_stream_wake_cursor

        # The real claimed producer has already closed and sealed its retained
        # intent. Observe the later replay without acquiring a new writer lease.
        await require_conversation_access(writer.conversation_id, writer.user_id)
        cursor = await capture_conversation_stream_wake_cursor(writer.conversation_id, tenant_id=tenant_id)
        initial_revision = await conversation_revision(writer.conversation_id)
        observer = conversation_change_events(
            writer.conversation_id,
            writer.user_id,
            tenant_id=tenant_id,
            cursor=cursor,
            revision=initial_revision,
        )
        try:
            initial = await anext(observer)
            assert initial["content"] == {"conversation_id": writer.conversation_id, "revision": initial_revision}
            assert await drain_outbox(limit=1) == 1
            # This transaction-owned replay need not emit a wake hint. The
            # observer must recover it through its real 30-second scalar check.
            changed = await asyncio.wait_for(anext(observer), timeout=35)
            assert changed["content"]["revision"] != initial_revision
            assert changed["content"] == {"conversation_id": writer.conversation_id, "revision": changed["event_id"]}
            assert await conversation_revision(writer.conversation_id) == changed["event_id"]
            timeline = await get_conversation_timeline(
                request=Request(
                    {"type": "http", "method": "GET", "path": f"/{writer.conversation_id}/timeline", "headers": []}
                ),
                conversation_id=writer.conversation_id,
                current_user=principal,
                scope="visible",
            )
            transcript = [
                content
                for message in timeline["messages"]
                for content in [
                    message["content"],
                    *[event["content"] for event in message.get("unifiedEvents", []) if event["type"] == "delta"],
                ]
            ]
            assert "Owned delayed output" in transcript
        finally:
            await observer.aclose()
    else:
        assert await drain_outbox(limit=1) == 1
    if producer == "claimed":
        assert "_writer_intents" not in (await get_job(job_id))["metadata"]
        if outcome == "completed":
            assert await delete_job(job_id)
            assert await get_job(job_id) is None
        else:
            with pytest.raises(BatchJobDeletionConflict):
                await delete_job(job_id)  # Actual retry requeued this row before the retained intent drained.
            assert (await get_job(job_id))["status"] == "queued"
    assert await _get_row(row_id) is None
    db = await get_database()
    async with db.async_session_factory() as session:
        inputs = (
            await session.execute(
                sa.text(
                    "SELECT id, extra_metadata->>'child_notice_receipt' FROM conversation_parts "
                    "WHERE conversation_id=:id AND part_type='user'"
                ),
                {"id": writer.conversation_id},
            )
        ).all()
        # A real child settlement publishes its ordinary completion input;
        # replaying the retained output may not invent any other user input.
        assert inputs == ([(f"msg_bg_{job_id}", "true")] if producer == "claimed" else [])
        if kind == "snapshot":
            assert (
                await session.scalar(
                    sa.text("SELECT COUNT(*) FROM llm_request_snapshots WHERE usage_event_key=:key"), {"key": target}
                )
                == 1
            )
        elif kind == "execution_part":
            response = await ConversationPartReadStore(db).get_conversation_part(
                build_execution_response_part_id(target), session=session
            )
            assert response is not None and response.status == "failed"
            assert response.output_data == {"partial": "Completed evidence"}
            assert response.error_info["message"] == "Child failed"
            assert (
                await session.scalar(
                    sa.text(
                        "SELECT COUNT(*) FROM batch_jobs WHERE metadata->>'operation'='subtree_cancellation' "
                        "AND metadata->'config'->>'conversation_id'=:id"
                    ),
                    {"id": writer.conversation_id},
                )
                == 1
            )
        else:
            part = await ConversationPartReadStore(db).get_conversation_part(target, session=session)
            assert part is not None and part.content == "Owned delayed output"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["text", "reasoning", "execution_part", "snapshot"])
async def test_sealed_intent_cannot_restore_a_discarded_response(protected_writer, monkeypatch, kind):
    from framework.conversation_management.conversation_service import ConversationService
    from framework.execution_contract import build_execution_response_part_id

    async with protected_writer() as writer:
        row_id, target = await _queue_protected_intent(writer, kind, monkeypatch)
        await ConversationService.finalize_run(writer.run_id, status="completed")
    db = await get_database()
    await mark_conversation_parts_replaced_by_root_call_ids(
        ConversationPartStore(db), writer.conversation_id, [writer.call_id]
    )
    assert await drain_outbox(limit=1) == 0
    row = await _get_row(row_id)
    assert row is not None and row["last_error"]
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(
                sa.text(
                    "SELECT next_retry_at='infinity'::timestamptz FROM persistence_outbox WHERE id=CAST(:id AS uuid)"
                ),
                {"id": row_id},
            )
            is True
        )
        if kind == "snapshot":
            assert (
                await session.scalar(
                    sa.text("SELECT COUNT(*) FROM llm_request_snapshots WHERE usage_event_key=:key"), {"key": target}
                )
                == 0
            )
        else:
            saved_id = build_execution_response_part_id(target) if kind == "execution_part" else target
            assert await ConversationPartReadStore(db).get_conversation_part(saved_id, session=session) is None
        assert (
            await session.scalar(
                sa.text(
                    "SELECT COUNT(*) FROM batch_jobs WHERE metadata->>'operation'='subtree_cancellation' "
                    "AND metadata->'config'->>'conversation_id'=:id"
                ),
                {"id": writer.conversation_id},
            )
            == 0
        )


@pytest.mark.asyncio
async def test_released_unsealed_writer_cannot_enqueue_or_be_regranted_by_successor(protected_writer, monkeypatch):
    from framework.execution_contract import RootTurnAuthorityLost

    async with protected_writer() as writer:
        row_id, target = await _queue_protected_intent(writer, "text", monkeypatch)
    payload = {
        "conversation_id": writer.conversation_id,
        "call_id": writer.call_id,
        "root_call_id": writer.call_id,
        "part_id": f"late_{uuid4().hex}",
        "content": "Late",
        "seq": 2,
    }
    with pytest.raises(RootTurnAuthorityLost):
        await enqueue_outbox("record_text_segment", payload, apply_inline=False)
    # A new run on that same conversation cannot make the old envelope valid.
    from framework.conversation_management.conversation_service import ConversationService
    from framework.execution.root_turn import hold_root_turn
    from framework.execution.root_turn_authority import bind_root_turn

    successor = await ConversationService.create_run(
        conversation_id=writer.conversation_id,
        root_call_id=f"successor_{uuid4().hex}",
        user_id=writer.user_id,
        message_id=None,
    )
    async with hold_root_turn(
        tenant_id=get_current_tenant(), conversation_id=writer.conversation_id, run_id=successor.id
    ) as lease:
        with bind_root_turn(lease):
            assert await drain_outbox(limit=1) == 0
    assert (await _get_row(row_id))["last_error"]
    assert await ConversationPartReadStore(await get_database()).get_conversation_part(target) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler",
    [
        "complete_execution_part",
        "record_text_segment",
        "record_reasoning_segment",
        "record_llm_request_snapshot",
    ],
)
@pytest.mark.parametrize("envelope", [False, True], ids=["legacy", "invalid-version"])
async def test_unproven_protected_rows_park_without_invoking_their_writer(handler, envelope):
    intent = {"conversation_id": f"legacy_{uuid4().hex}", "call_id": "legacy_call", "part_id": "legacy_part"}
    payload = {"version": True, "writer": {}, "intent": intent} if envelope else intent
    db = await get_database()
    async with db.async_session_factory() as session:
        row_id = await session.scalar(
            sa.text(
                "INSERT INTO persistence_outbox (handler,payload) "
                "VALUES (:handler,CAST(:payload AS jsonb)) RETURNING id"
            ),
            {"handler": handler, "payload": json.dumps(payload)},
        )
        await session.commit()
    assert await drain_outbox(limit=1) == 0
    async with db.async_session_factory() as session:
        row = (
            (
                await session.execute(
                    sa.text(
                        "SELECT last_error,next_retry_at='infinity'::timestamptz AS parked "
                        "FROM persistence_outbox WHERE id=:id"
                    ),
                    {"id": row_id},
                )
            )
            .mappings()
            .one()
        )
        assert row["parked"] is True and row["last_error"]
        assert (
            await session.scalar(
                sa.text("SELECT COUNT(*) FROM conversation_parts WHERE conversation_id=:id"),
                {"id": intent["conversation_id"]},
            )
            == 0
        )


@pytest.mark.asyncio
async def test_explicit_standalone_snapshot_keeps_its_independent_diagnostic_path(monkeypatch):
    from framework import outbox_service, request_capture

    monkeypatch.setattr(request_capture, "LLM_REQUEST_SNAPSHOT_ENABLED", True)

    def defer(coro, **_kwargs):
        coro.close()

    monkeypatch.setattr(outbox_service, "fire_and_forget", defer)
    key = f"standalone_{uuid4().hex}"
    assert await request_capture.record_llm_request_snapshot(
        tenant_id=get_current_tenant(),
        context=None,
        usage_event_key=key,
        messages=[{"role": "system", "content": "Standalone provider input"}],
        tools=None,
        params={"model": "openai/gpt-5.4"},
    )
    assert await drain_outbox(limit=1) == 1
    db = await get_database()
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(
                sa.text("SELECT COUNT(*) FROM llm_request_snapshots WHERE usage_event_key=:key"), {"key": key}
            )
            == 1
        )


@pytest.mark.asyncio
async def test_unsealed_replay_hint_can_observe_actual_normal_seal_and_release(protected_writer, monkeypatch):
    """The unlocked hint cannot turn genuine normal completion into lost authority."""
    from framework.conversation_management.conversation_service import ConversationService
    from framework.database import response_write_fences

    hint_read = asyncio.Event()
    continue_replay = asyncio.Event()
    original_fence = response_write_fences.fence_root_turn_transaction
    replay_task = None

    async def pause_after_unsealed_hint(session, authority):
        # The replay holds no live lease, so its only root fence is the one guard_saved takes after reading
        # its actual sealed=False hint. The producer's real finalization remains free to validate its own lease.
        if asyncio.current_task() is replay_task:
            hint_read.set()
            await continue_replay.wait()
        await original_fence(session, authority)

    try:
        async with protected_writer() as writer:
            row_id, target = await _queue_protected_intent(writer, "text", monkeypatch)
            monkeypatch.setattr(response_write_fences, "fence_root_turn_transaction", pause_after_unsealed_hint)
            replay_task = asyncio.create_task(drain_outbox(limit=1))
            await asyncio.wait_for(hint_read.wait(), timeout=10)
            await ConversationService.finalize_run(writer.run_id, status="completed")
        # The actual lease owner has now released, after its real finalization TX.
        continue_replay.set()
        assert await asyncio.wait_for(replay_task, timeout=10) == 1
        assert await _get_row(row_id) is None
        part = await ConversationPartReadStore(await get_database()).get_conversation_part(target)
        assert part is not None and part.content == "Owned delayed output"
    finally:
        continue_replay.set()
        if replay_task is not None and not replay_task.done():
            replay_task.cancel()
            await asyncio.gather(replay_task, return_exceptions=True)
