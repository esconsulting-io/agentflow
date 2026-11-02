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
import json
import os
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa

from framework.database.base import ConversationPartData
from framework.database.connection import get_database, set_current_tenant
from framework.database.migration_models import Agent, Conversation
from framework.execution.runtime_partition import current_personal_scope_partition, current_runtime_scope_partition
from framework.services.child_message_wake_jobs import child_message_wake_job_id
from framework.services.outbox_handlers import (
    HANDLER_RECORD_LLM_USAGE,
    HANDLER_TRIGGER_CHILD_MESSAGE_WAKE,
)
from framework.services.outbox_service import (
    TerminalOutboxError,
    _handlers,
    drain_outbox,
    enqueue_outbox,
    get_outbox_queue_depth,
    register_outbox_handler,
)
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


@pytest.fixture(autouse=True)
def _tenant_context():
    set_current_tenant(os.getenv("TENANT", "syncly"))
    try:
        yield
    finally:
        set_current_tenant(None)


@pytest.fixture(autouse=True)
async def _cleanup_table():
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
                "SELECT id, handler, payload, attempts, last_error, next_retry_at "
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
            "tenant_name": os.getenv("TENANT", "syncly"),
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
        assert row["last_error"] == "terminal: exact rate-card snapshot is corrupt"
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
        from framework.batch.processor import process_async_job
        from framework.services import child_message_wake_jobs, outbox_service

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
                        owner_user_id=payload["user_id"],
                        agent_id=agent_id,
                        scope_partition_key=scope_partition_key,
                    )
                )
                await session.commit()
            await db.create_conversation_part(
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

            monkeypatch.setattr("config.settings.RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
            wake_parent = AsyncMock(side_effect=_wake_parent_in_conversation_partition)
            monkeypatch.setattr(child_message_wake_jobs, "wake_parent_with_child_message", wake_parent)
            await process_async_job(
                wake_job_id,
                request_payload={"operation": row["metadata"]["operation"], **row["metadata"]["config"]},
                tenant_id=os.environ["TENANT"],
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
