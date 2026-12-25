"""Tail deletion uses the same real root authority as chat without minting a run."""

import asyncio

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select, text

from agentflow_core.app.conversations import root_turn
from agentflow_core.app.endpoints import conversations
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.database.migration_models import ConversationPart
from agentflow_core.execution.root_turn import hold_root_turn
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]


async def test_delete_tail_rejects_a_live_root_owner_then_replaces_and_invalidates_checkpoint_without_a_fake_run():
    tenant = get_current_tenant()
    principal = set_full_context_fixture(None, tenant, canonical_test_user_id("truncate-owner"))
    conversation = await ConversationService.create_conversation(
        owner_user_id=principal.user_id,
        metadata={ConversationService.MEMORY_CHECKPOINT_METADATA_KEY: {"covered_until_seq": 2}},
    )
    db = await get_database()
    async with db.async_session_factory() as session:
        session.add_all(
            [
                ConversationPart(
                    id=f"tail-{seq}",
                    conversation_id=conversation.id,
                    seq=seq,
                    part_type="user" if seq % 2 == 0 else "agent_text",
                    content=f"Message {seq}",
                )
                for seq in range(4)
            ]
        )
        await session.commit()
    app = FastAPI()
    app.include_router(conversations.router)
    app.dependency_overrides[conversations.get_current_principal] = lambda: principal
    acquired, release = asyncio.Event(), asyncio.Event()

    async def independent_owner():
        async with hold_root_turn(tenant_id=tenant, conversation_id=conversation.id):
            acquired.set()
            await release.wait()

    holder = asyncio.create_task(independent_owner())
    try:
        await asyncio.wait_for(acquired.wait(), 5)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            path = f"/conversations/{conversation.id}/parts/tail-2"
            denied = await client.delete(path)
            assert denied.status_code == 409, denied.text
            assert (
                denied.json()["detail"]
                == "A conversation turn still owns the timeline; retry truncation after it settles"
            )
            async with db.async_session_factory() as session:
                assert (
                    await session.scalar(
                        text(
                            "SELECT count(*) FROM conversation_parts "
                            "WHERE conversation_id=:id AND replaced_at IS NOT NULL"
                        ),
                        {"id": conversation.id},
                    )
                    == 0
                )
            release.set()
            await holder
            deleted = await client.delete(path)
            assert deleted.status_code == 204, deleted.text
    finally:
        release.set()
        await holder
    async with db.async_session_factory() as session:
        rows = (
            await session.execute(
                select(ConversationPart.seq, ConversationPart.replaced_at)
                .where(ConversationPart.conversation_id == conversation.id)
                .order_by(ConversationPart.seq)
            )
        ).all()
        assert [(row.seq, row.replaced_at is not None) for row in rows] == [
            (0, False),
            (1, False),
            (2, True),
            (3, True),
        ]
        assert (
            await session.scalar(
                text("SELECT count(*) FROM conversation_runs WHERE conversation_id=:id"), {"id": conversation.id}
            )
            == 0
        )
    saved = await ConversationService.get_conversation(conversation.id)
    assert saved.metadata[ConversationService.MEMORY_CHECKPOINT_METADATA_KEY] is None


async def test_tail_retry_keeps_unsettled_child_after_its_root_finishes(monkeypatch):
    from agentflow_core.cancellation import deregister_call
    from agentflow_core.context.call_registration import register_call
    from agentflow_core.database.base import ConversationTruncationBlocked
    from agentflow_core.database.job_control.job_identity import TOOL_ASYNC_JOB_ID_PREFIX, async_job_id
    from agentflow_core.database.migration_models import ConversationRun

    tenant = get_current_tenant()
    principal = set_full_context_fixture(None, tenant, canonical_test_user_id("truncate-descendant-owner"))
    conversation = await ConversationService.create_conversation(owner_user_id=principal.user_id)
    root, child = "truncate-root", "truncate-child"
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        session.add_all(
            [
                ConversationPart(
                    id="truncate-input",
                    conversation_id=conversation.id,
                    seq=0,
                    part_type="user",
                    content="Send after approval",
                ),
                ConversationPart(
                    id="truncate-tool",
                    conversation_id=conversation.id,
                    seq=1,
                    part_type="tool_request",
                    content="{}",
                    call_id=child,
                    parent_call_id=root,
                    root_call_id=root,
                    status="running",
                ),
                ConversationRun(
                    id="truncate-run",
                    conversation_id=conversation.id,
                    message_id="truncate-input",
                    root_call_id=root,
                    status="running",
                    user_id=principal.user_id,
                ),
            ]
        )
    root_token = await register_call(root, tenant=tenant, user_id=principal.user_id, require_distributed=True)
    child_handle = async_job_id(TOOL_ASYNC_JOB_ID_PREFIX, conversation.id, child)
    child_token = await register_call(child_handle, tenant=tenant, user_id=principal.user_id, require_distributed=True)

    async def finish_root():
        await root_token.wait()
        async with db.async_session_factory() as session, session.begin():
            await session.execute(text("UPDATE conversation_runs SET status='cancelled' WHERE id='truncate-run'"))
        await deregister_call(root)

    root_task = asyncio.create_task(finish_root())
    app = FastAPI()
    app.include_router(conversations.router)
    app.dependency_overrides[conversations.get_current_principal] = lambda: principal
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            path = f"/conversations/{conversation.id}/parts/truncate-input"
            assert (await client.delete(path)).status_code == 409
            await asyncio.wait_for(root_task, 5)
            assert child_token.is_set()
            # The terminal root must not disappear from the next cancellation inventory.
            assert (await client.delete(path)).status_code == 409
            with pytest.raises(ConversationTruncationBlocked):
                await root_turn.truncate_from_user_part(conversation.id, "truncate-input")
            async with db.async_session_factory() as session:
                rows = (
                    (
                        await session.execute(
                            select(ConversationPart).where(ConversationPart.conversation_id == conversation.id)
                        )
                    )
                    .scalars()
                    .all()
                )
                assert all(row.replaced_at is None for row in rows)
                assert next(row.status for row in rows if row.id == "truncate-tool") == "running"
            # Simulate the rightful producer's terminal receipt, not a fabricated cancellation acknowledgement.
            async with db.async_session_factory() as session, session.begin():
                await session.execute(text("UPDATE conversation_parts SET status='cancelled' WHERE id='truncate-tool'"))
            await deregister_call(child_handle)
            assert (await client.delete(path)).status_code == 204
    finally:
        await deregister_call(root)
        await deregister_call(child_handle)
        root_task.cancel()
        await asyncio.gather(root_task, return_exceptions=True)


async def test_padded_historical_root_never_cancels_another_live_identity():
    from fastapi import HTTPException

    from agentflow_core.app.endpoints.cancellation import cancel_active_runs_for_conversation
    from agentflow_core.cancellation import deregister_call
    from agentflow_core.context.call_registration import register_call
    from agentflow_core.database.migration_models import ConversationRun

    tenant = get_current_tenant()
    principal = set_full_context_fixture(None, tenant, canonical_test_user_id("truncate-identity-owner"))
    conversation = await ConversationService.create_conversation(owner_user_id=principal.user_id)
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        session.add(
            ConversationRun(
                id="padded-run",
                conversation_id=conversation.id,
                root_call_id=" exact-root ",
                status="running",
                user_id=principal.user_id,
            )
        )
    token = await register_call("exact-root", tenant=tenant, user_id=principal.user_id, require_distributed=True)
    try:
        with pytest.raises(HTTPException) as blocked:
            await cancel_active_runs_for_conversation(
                conversation.id,
                tenant=tenant,
                user_id=principal.user_id,
                require_settled=True,
                settle_timeout_seconds=0,
            )
        assert blocked.value.status_code == 409
        assert not token.is_set()
    finally:
        await deregister_call("exact-root")
