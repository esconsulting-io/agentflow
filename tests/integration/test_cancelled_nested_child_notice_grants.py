"""A cancelled nested child notifies its still-running manager's conversation only while its owner may edit it.

Real PostgreSQL grants, batch jobs and outbox; the notice rides Stage 2's durable background follow-up.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.batch import job_cancellation, job_store
from agentflow_core.database.connection import get_async_session
from agentflow_core.database.job_control.job_identity import SUBTREE_CANCELLATION_OPERATION
from agentflow_core.database.outbox_contract import HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP
from agentflow_core.execution_contract import build_execution_part_id, build_execution_response_part_id
from tests.fixtures.principals import canonical_test_user_id
from tests.integration.conftest import CompletionIntent
from tests.integration.test_root_background_cancellation import background_child

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def grant_editor(state: CompletionIntent) -> str:
    editor = canonical_test_user_id(f"notice_editor_{uuid.uuid4().hex}")
    async with get_async_session() as session:
        await session.execute(
            sa.text(
                "INSERT INTO conversation_grants (id, conversation_id, grantee_type, grantee_id, access_level, "
                "grant_source) VALUES (:id, :cid, 'user', :editor, 'editor', 'direct_share')"
            ),
            {"id": f"grant_{uuid.uuid4().hex}", "cid": state.cid, "editor": editor},
        )
        await session.commit()
    return editor


async def notices(child_job_id: str) -> list[dict]:
    async with get_async_session() as session:
        rows = await session.execute(
            sa.text("SELECT payload FROM persistence_outbox WHERE handler=:handler AND payload->>'job_id'=:job"),
            {"handler": HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, "job": child_job_id},
        )
    return list(rows.scalars())


@pytest.mark.parametrize("grant", ["active", "revoked"])
async def test_cancelled_nested_child_of_editor_manager_notifies_only_with_a_live_grant(completion_intent, grant):
    """Fails if an editor's manager misses its child's cancellation, or a revoked editor still wakes the chat."""
    state = completion_intent
    editor = await grant_editor(state)
    manager_call, _manager_job = await background_child(state, owner=editor)
    _child_call, child_job = await background_child(state, owner=editor, parent_call_id=manager_call, depth=2)
    if grant == "revoked":
        async with get_async_session() as session:
            await session.execute(
                sa.text("UPDATE conversation_grants SET revoked_at=now() WHERE conversation_id=:cid"),
                {"cid": state.cid},
            )
            await session.commit()

    assert await job_cancellation.mark_cancelled(child_job) is True

    saved = await notices(child_job)
    if grant == "revoked":
        assert saved == []
        return
    assert len(saved) == 1
    assert (saved[0]["success"], saved[0]["result"]["status"], saved[0]["trigger_display"]) == (
        False,
        "cancelled",
        "Background sub-agent cancelled",
    )


async def test_cancelled_root_child_and_orphaned_child_send_no_notice(completion_intent):
    """Fails if the root that issued a Stop, or a manager that already finished, is woken by the cancellation."""
    state = completion_intent
    _root_child_call, root_child_job = await background_child(state)
    manager_call, manager_job = await background_child(state, status="queued")
    _orphan_call, orphan_job = await background_child(state, parent_call_id=manager_call, depth=2)
    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE batch_jobs SET status='completed', completed_at=now() WHERE id=:id"), {"id": manager_job}
        )
        await session.commit()

    assert await job_cancellation.mark_cancelled(root_child_job) is True
    assert await job_cancellation.mark_cancelled(orphan_job) is True

    assert await notices(root_child_job) == []
    assert await notices(orphan_job) == []

    # Unlike the settled parent above, this manager could receive a notice.
    # Losing a source transcript must still cancel the real job, without
    # inventing a response or telling that live manager it has a result.
    live_manager, _live_manager_job = await background_child(state)
    for missing in ("request", "conversation"):
        call_id, job_id = await background_child(state, parent_call_id=live_manager, depth=2)
        request_id = build_execution_part_id(state.cid, call_id)
        async with get_async_session() as session:
            if missing == "request":
                await session.execute(sa.text("DELETE FROM conversation_parts WHERE id=:id"), {"id": request_id})
            else:
                # Batch-job configuration retains the source identity after
                # actual Conversation deletion cascades its transcript rows.
                await session.execute(sa.text("DELETE FROM conversations WHERE id=:id"), {"id": state.cid})
            await session.commit()
        assert await job_cancellation.mark_cancelled(job_id) is True
        assert (await job_store.get_status(job_id))["status"] == "cancelled"
        assert await notices(job_id) == []
        async with get_async_session() as session:
            assert (
                await session.scalar(
                    sa.text("SELECT count(*) FROM conversation_parts WHERE id IN (:request, :response)"),
                    {"request": request_id, "response": build_execution_response_part_id(request_id)},
                )
                == 0
            )
            retained_stops = await session.scalar(
                sa.text("""SELECT count(*) FROM batch_jobs
                    WHERE metadata->>'operation'=:operation
                      AND metadata->'config'->>'conversation_id'=:cid
                      AND metadata->'config'->>'parent_call_id'=:call_id"""),
                {"cid": state.cid, "call_id": call_id, "operation": SUBTREE_CANCELLATION_OPERATION},
            )
            assert retained_stops == 1
