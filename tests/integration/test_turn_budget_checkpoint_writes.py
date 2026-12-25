"""Identical checkpoints avoid metadata rewrites without bypassing ownership checks."""

from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.agents._models import TurnState
from agentflow_core.agents.delegated_turn_checkpoint_service import (
    prepare_delegated_turn_resume,
    save_delegated_turn_checkpoint,
)
from agentflow_core.agents.delegation_events import save_delegation_turn_budget_checkpoint
from agentflow_core.batch.job_store import create_job, mark_processing
from agentflow_core.database.connection import get_async_session
from agentflow_core.database.job_control.job_claim import BatchJobClaimLost
from agentflow_core.database.job_control.job_identity import sub_agent_async_job_id
from agentflow_core.job_admission import JobMetadata
from agentflow_core.models.turn_budget import _TURN_CHECKPOINT_STATE_FIELDS, TurnBudget
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("native_wait", [True, False], ids=["native-wait", "ordinary-refunded-turn"])
async def test_equal_checkpoints_skip_rewrite_but_changed_budget_and_lost_claim_are_checked(
    processing_tenant, native_wait
):
    user = canonical_test_user_id("checkpoint-writer")
    set_full_context_fixture(None, processing_tenant, user, agent_id="checkpoint-agent")
    conversation_id, call_id = "checkpoint-conversation", "checkpoint-call"
    job_id = "checkpoint_" + uuid4().hex if native_wait else sub_agent_async_job_id(conversation_id, call_id)
    await create_job(
        job_id,
        user,
        [{}],
        JobMetadata(
            operation="sub_agent_async",
            config=(
                {"event_wait": {"state": "bound", "executing_agent_id": "checkpoint-agent", "binding_id": str(uuid4())}}
                if native_wait
                else {"conversation_id": conversation_id, "tool_call_id": call_id}
            ),
        ),
    )
    claim = await mark_processing(job_id)
    assert claim is not None
    state = TurnState(turn=1 if native_wait else 0)
    checkpoint = {
        "version": 4 if native_wait else 5,
        **({"turn_stream_retries": 0, "total_turn_stream_retries": 0} if native_wait else {}),
        "turn_budget_warning_injected": False,
        **TurnBudget(base_max_turns=4).to_audit_dict(turn=state.turn),
        **{name: getattr(state, name) for name in _TURN_CHECKPOINT_STATE_FIELDS},
    }

    async def save(value):
        if native_wait:
            await save_delegation_turn_budget_checkpoint(claim, value)
        else:
            await save_delegated_turn_checkpoint(
                claim, conversation_id=conversation_id, call_id=call_id, checkpoint=value
            )

    path = "{config,event_wait,turn_budget_checkpoint}" if native_wait else "{config,delegated_turn_checkpoint,budget}"

    async def snapshot():
        async with get_async_session() as session:
            return (
                await session.execute(
                    sa.text(f"""SELECT xmin::text,
                metadata #> '{path}' AS checkpoint FROM batch_jobs WHERE id=:id"""),
                    {"id": job_id},
                )
            ).one()

    await save(checkpoint)
    first = await snapshot()
    if not native_wait:
        resume = await prepare_delegated_turn_resume(claim)
        assert resume is not None and resume.executing_agent_id == "checkpoint-agent"
        assert dict(resume.turn_budget_checkpoint) == checkpoint
        set_full_context_fixture(None, processing_tenant, user, agent_id="another-agent")
        with pytest.raises(PermissionError, match="another executing agent"):
            await save({**checkpoint, "empty_response_retries": 1})
        assert await snapshot() == first
        set_full_context_fixture(None, processing_tenant, user, agent_id="checkpoint-agent")
    await save(dict(checkpoint))
    assert await snapshot() == first
    changed = {**checkpoint, "empty_response_retries": checkpoint["empty_response_retries"] + 1}
    await save(changed)
    next_state = await snapshot()
    assert next_state.xmin != first.xmin and next_state.checkpoint == changed
    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE batch_jobs SET claim_token=:token WHERE id=:id"), {"token": uuid4(), "id": job_id}
        )
        await session.commit()
    with pytest.raises(BatchJobClaimLost):
        await save(changed)
    assert (await snapshot()).checkpoint == changed

    if not native_wait:
        with pytest.raises(BatchJobClaimLost):
            await prepare_delegated_turn_resume(claim)
