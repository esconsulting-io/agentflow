"""Processing child cancellation revokes its durable claim before signaling the runner."""

from __future__ import annotations

from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.app.endpoints import cancellation
from agentflow_core.batch import job_cancellation, job_store
from agentflow_core.database.connection import get_database
from agentflow_core.database.job_control import job_claim, job_identity
from agentflow_core.database.migration_models import Agent as AgentRow, Conversation, ConversationPart
from agentflow_core.execution_contract import build_execution_part_id
from agentflow_core.job_admission import JobMetadata
from agentflow_core.utils.datetime_utils import utc_now_aware
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_processing_child_claim_and_request_are_settled_before_runtime_signal(processing_tenant, monkeypatch):
    suffix = uuid4().hex
    agent_id, conversation_id = f"parent_{suffix}", f"conversation_{suffix}"
    call_id, parent_call_id = f"child_call_{suffix}", f"root_call_{suffix}"
    user_id = canonical_test_user_id(f"auth0|cancel-owner-{suffix}")
    task_id = job_identity.sub_agent_async_job_id(conversation_id, call_id)
    principal = authenticated_principal_fixture(user_id=user_id, tenant_name=processing_tenant)
    db = await get_database()

    async with db.async_session_factory() as session:
        session.add(AgentRow(id=agent_id, name=f"Parent{suffix}"))
        await session.flush()
        session.add(
            Conversation(
                id=conversation_id, origin_type="user_chat", agent_id=agent_id, owner_user_id=user_id, extra_metadata={}
            )
        )
        session.add(
            ConversationPart(
                id=build_execution_part_id(conversation_id, call_id),
                conversation_id=conversation_id,
                part_type="sub_agent_request",
                seq=0,
                call_id=call_id,
                parent_call_id=parent_call_id,
                root_call_id=parent_call_id,
                tool_name="research_child",
                input_data={"input": "Research this"},
                status="running",
                started_at=utc_now_aware(),
            )
        )
        await session.commit()

    await job_store.create_job(
        task_id,
        user_id,
        [],
        JobMetadata(
            operation="sub_agent_async",
            config={
                "agent_id": agent_id,
                "conversation_id": conversation_id,
                "tool_call_id": call_id,
                "tool_name": "research_child",
                "parent_call_id": parent_call_id,
                "root_call_id": parent_call_id,
                "request_context": {},
            },
        ),
    )
    old_claim = await job_store.mark_processing(task_id)
    assert old_claim is not None

    signal_observations = []
    subtree_dispatches = []

    def _schedule_subtree(job_id_arg, payload, *, tenant_id, user_id):
        subtree_dispatches.append((job_id_arg, payload, tenant_id, user_id))

    async def _signal(task_id_arg: str, *, tenant: str, user_id: str) -> bool:
        assert (task_id_arg, tenant, user_id) == (task_id, processing_tenant, principal.user_id)
        assert len(subtree_dispatches) == 1
        async with db.async_session_factory() as session, session.begin():
            job = (
                (
                    await session.execute(
                        sa.text(
                            """
                        SELECT status, claim_token, claim_owner_id, claim_started_at, lease_expires_at, heartbeat_at
                        FROM batch_jobs WHERE id=:id
                        """
                        ),
                        {"id": task_id},
                    )
                )
                .mappings()
                .one()
            )
            request_status = await session.scalar(
                sa.text("SELECT status FROM conversation_parts WHERE id=:id"),
                {"id": build_execution_part_id(conversation_id, call_id)},
            )
            assert job["status"] == "cancelled"
            assert job["claim_token"] is None
            assert job["claim_owner_id"] is None
            assert job["claim_started_at"] is None
            assert job["lease_expires_at"] is None
            assert job["heartbeat_at"] is None
            assert request_status == "cancelled"
            with pytest.raises(job_claim.BatchJobClaimLost):
                await job_claim.lock_processing_claim_in_session(session, old_claim)
            signal_observations.append((job["status"], request_status))
        return True

    monkeypatch.setattr(cancellation, "cancel_call", _signal)
    monkeypatch.setattr(job_cancellation, "schedule_subtree_cancellation", _schedule_subtree)
    response = await cancellation.cancel_background_task(task_id, current_user=principal)

    assert response == {
        "success": True,
        "task_id": task_id,
        "status": "cancelled",
        "message": f"Background task '{task_id}' has been cancelled",
    }
    assert signal_observations == [("cancelled", "cancelled")]
    assert len(subtree_dispatches) == 1
    assert subtree_dispatches[0][2:] == (processing_tenant, principal.user_id)
