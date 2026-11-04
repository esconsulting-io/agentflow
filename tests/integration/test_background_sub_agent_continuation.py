"""Real PostgreSQL proof: continuation is atomic, isolated, and idempotent."""

import asyncio
from hashlib import sha256
import json
from types import SimpleNamespace
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
import pytest

from framework.agents.sub_agent import SubAgent
from framework.batch.job_store import (
    JobMetadata,
    create_job,
    delete_job,
    get_status,
    mark_cancelled,
    mark_completed,
    mark_failed,
    mark_processing,
    sub_agent_async_job_id,
)
from framework.batch.processor import _approved_sub_agent_runner, _validate_sub_agent_approval_arguments
from framework.context.tool_context import clear_context, set_tool_approval_policies
from framework.database.connection import get_current_tenant, get_database
from framework.exceptions import ToolError
from framework.execution.runtime_context import RuntimeContext
from framework.models.approval_models import ApprovalConfig, ApprovalStatus
from framework.models.executable import Event, EventType
from framework.services import executable_approval
from framework.services.approval_manager import get_approval_manager
from framework.services.conversation_service import ConversationService
from framework.services.execution_contract import build_execution_part_id
from framework.services.execution_service import ExecutionService
from framework.services.sub_agent_continuation import continue_sub_agent
from framework.services.sub_agent_messaging_service import SubAgentJob
from framework.tools.runtime_context import (
    ToolConversationContext,
    ToolExecutionContext,
    ToolPrincipalContext,
    ToolRuntimeContext,
)
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.internal.background_sub_agents import get_sub_agent_progress, message_sub_agent


class _Handoff(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticket_id: str


class _HandoffChild(SubAgent):
    _sub_agent_input_model = _Handoff


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("terminal_status", "terminal_outcome"),
    [("completed", None), ("failed", "incomplete"), ("failed", None), ("cancelled", None)],
)
async def test_competing_continuations_keep_one_successor_and_own_history(
    requires_database, monkeypatch, terminal_status, terminal_outcome
):
    tenant = get_current_tenant()
    user_id = canonical_test_user_id("continuation-owner")
    set_full_context_fixture(bearer_token=None, tenant_id=tenant, user_id=user_id, agent_id="parent-agent")
    set_tool_approval_policies("always")
    conv = await ConversationService.create_conversation(
        title="Background continuation regression", owner_user_id=user_id
    )
    db = await get_database()
    call_id = f"child_{uuid4().hex}"
    job_id = sub_agent_async_job_id(conv.id, call_id)
    runtime = ToolRuntimeContext(
        execution=ToolExecutionContext(call_id="message", parent_call_id="parent_next", root_call_id="parent_next"),
        conversation=ToolConversationContext(conversation_id=conv.id),
        identity=ToolPrincipalContext(tenant_id=tenant, user_id=user_id, agent_id="parent-agent"),
    )
    config = {
        "agent_id": "parent-agent",
        "parent_call_id": "parent",
        "root_call_id": "parent",
        "conversation_id": conv.id,
        "tool_call_id": call_id,
        "tool_name": "Counter",
        "raw_args": json.dumps({"ticket_id": "ticket-6", "blocking": False}),
        "scoped_history": [{"role": "user", "content": "Earlier round: 4"}],
        "request_context": RuntimeContext(background_task_id=job_id).to_payload(),
    }
    successor_id = sub_agent_async_job_id(conv.id, f"continue_{sha256(job_id.encode()).hexdigest()[:32]}")
    second_successor_id = None
    try:
        await create_job(job_id, user_id, [], JobMetadata(operation="sub_agent_async", config=config, tenant_id=tenant))
        seq = await db.reserve_conversation_part_seq_block(conv.id, 4)
        for scope, text, offset in [(call_id, "Reached 5 of 6", 0), ("unrelated", "OTHER CHILD SECRET", 1)]:
            await ExecutionService.record_agent_text_segment(
                conversation_id=conv.id,
                call_id=scope,
                parent_call_id=scope,
                root_call_id="parent",
                content=text,
                seq=seq + offset,
            )
        await ExecutionService.start_execution_part(
            call_id=call_id,
            conversation_id=conv.id,
            tool_name="Counter",
            part_type="sub_agent_request",
            input_data=json.loads(config["raw_args"]),
            display_metadata={"display_name": "Relay counter", "icon": "keyword-tag"},
            parent_call_id="parent",
            root_call_id="parent",
            seq=seq + 2,
        )
        if terminal_status == "completed":
            child = _HandoffChild(name="Counter", llm_service=SimpleNamespace())

            async def execute_approved(*, message, **kwargs):
                assert json.loads(message)["ticket_id"] == "approved-ticket"
                persisted = await db.get_conversation_part(build_execution_part_id(conv.id, call_id))
                assert persisted.input_data["ticket_id"] == "approved-ticket"
                yield Event.end(call_id=call_id, result="Reached 5 of 6")

            monkeypatch.setattr(child, "execute_as_tool", execute_approved)
            # The approval card reaches the chat owner; this harness has no live client or delegated principal.
            monkeypatch.setattr(executable_approval, "approval_can_reach_approver", lambda **_: True)
            async for event in _approved_sub_agent_runner(
                sub_agent=child,
                approval_config=ApprovalConfig(timeout_seconds=30),
                raw_args=config["raw_args"],
                tool_call_id=call_id,
                tool_name="Counter",
                conversation_id=conv.id,
                message_id=None,
                parent_call_id="parent",
                root_call_id="parent",
                cancellation_token=asyncio.Event(),
                runner_kwargs={},
                unattended=False,
            ):
                if event.type == EventType.APPROVAL_REQUIRED:
                    await get_approval_manager().respond_to_approval(
                        event.content["id"],
                        ApprovalStatus.APPROVED,
                        user_id,
                        modified_arguments={"ticket_id": "approved-ticket", "blocking": False},
                    )
        await ExecutionService.complete_execution_part(
            build_execution_part_id(conv.id, call_id),
            output_data={"result": "Reached 5 of 6"},
            status=terminal_status,
            extra_metadata={"terminal_outcome": terminal_outcome, "stop_reason": "max_turns", "truncated": True}
            if terminal_outcome
            else {},
        )
        ownership = await mark_processing(job_id)
        assert ownership is not None
        if terminal_status == "completed":
            await mark_completed(ownership)
        elif terminal_status == "cancelled":
            await mark_cancelled(job_id)
        else:
            await mark_failed(ownership, "incomplete")
        job = await get_status(job_id)
        assert job is not None

        progress = await get_sub_agent_progress(job_id, runtime=runtime)
        assert progress["status"] == terminal_status
        if terminal_outcome == "incomplete":
            assert progress["terminal_outcome"] == "incomplete"
            assert progress["stop_reason"] == "max_turns" and progress["truncated"] is True
            assert "message_sub_agent" in progress["note"]
        else:
            assert "terminal_outcome" not in progress

        if terminal_status == "cancelled" or (terminal_status == "failed" and terminal_outcome is None):
            with pytest.raises(ToolError, match=f"task is already {terminal_status}"):
                await message_sub_agent(job_id, "Continue", runtime=runtime)
            assert await get_status(successor_id) is None
            assert (await get_status(job_id))["status"] == terminal_status
            return

        attempts = await asyncio.gather(
            *(
                message_sub_agent(job_id, "Finish round 6", continue_after_reply=False, runtime=runtime)
                for _ in range(2)
            ),
            return_exceptions=True,
        )
        accepted = [result for result in attempts if isinstance(result, dict)]
        rejected = [result for result in attempts if isinstance(result, ToolError)]
        assert len(accepted) == len(rejected) == 1, attempts
        assert accepted[0]["task_id"] == successor_id
        assert accepted[0]["continued_from_task_id"] == job_id
        assert rejected[0].error_type == "TASK_NOT_RUNNING"
        successor_call_id = f"continue_{sha256(job_id.encode()).hexdigest()[:32]}"
        successor = await get_status(successor_id)
        assert successor is not None and successor["status"] == "queued"
        resumed = successor["metadata"]["config"]
        assert RuntimeContext.from_payload(resumed["request_context"]).background_task_id == successor_id
        assert resumed["continuation_approval_policy"] == "always"
        history = json.dumps(resumed["scoped_history"])
        assert "Earlier round: 4" in history and "Reached 5 of 6" in history
        assert "OTHER CHILD SECRET" not in history
        resumed_args = json.loads(resumed["raw_args"])
        child = _HandoffChild(name="Counter", llm_service=SimpleNamespace())
        _validate_sub_agent_approval_arguments(child, tool_name="Counter", arguments=resumed_args)
        assert resumed_args == {
            "ticket_id": "approved-ticket" if terminal_status == "completed" else "ticket-6",
            "blocking": False,
        }
        part = await db.get_conversation_part(build_execution_part_id(conv.id, successor_call_id))
        assert part is not None and part.status == "queued"
        assert part.extra_metadata["continued_from_task_id"] == job_id
        assert part.display_metadata == {"display_name": "Relay counter", "icon": "keyword-tag"}
        assert (await get_status(job_id))["status"] == terminal_status
        delegated = await db.get_conversation_part(f"dq_{successor_call_id}")
        assert delegated is not None and delegated.content == "Finish round 6"
        assert delegated.parent_call_id == successor_call_id
        pending = await ConversationService.get_pending_injections(conv.id, successor_call_id)
        assert [(part.content, part.extra_metadata["continue_after_reply"]) for part in pending] == [
            ("Finish round 6", False)
        ]
        assert resumed["initial_seq"] > delegated.seq > part.seq
        next_reserved = await db.reserve_conversation_part_seq_block(conv.id, 1)
        assert next_reserved >= part.seq + ConversationService.DEFAULT_SEQ_BLOCK_SIZE
        ownership = await mark_processing(successor_id)
        assert ownership is not None
        await mark_completed(ownership)
        successor = await get_status(successor_id)
        second = await message_sub_agent(successor_id, "Report the final count", mode="send", runtime=runtime)
        second_successor_id = second["task_id"]
        second_job = await get_status(second_successor_id)
        second_history = json.dumps(second_job["metadata"]["config"]["scoped_history"])
        assert "Finish round 6" in second_history
        assert "Reached 5 of 6" in second_history and "Earlier round: 4" in second_history
    finally:
        if second_successor_id:
            await delete_job(second_successor_id)
        if successor_id:
            await delete_job(successor_id)
        await delete_job(job_id)
        await ConversationService.delete_conversation(conv.id)
        clear_context()


@pytest.mark.asyncio
async def test_continuation_rolls_back_job_and_request_when_query_persistence_fails(requires_database, monkeypatch):
    conv = await ConversationService.create_conversation(title="Continuation rollback regression")
    db = await get_database()
    call_id = f"child_{uuid4().hex}"
    job_id = sub_agent_async_job_id(conv.id, call_id)
    successor_call_id = f"continue_{sha256(job_id.encode()).hexdigest()[:32]}"
    successor_id = sub_agent_async_job_id(conv.id, successor_call_id)
    config = {
        "conversation_id": conv.id,
        "tool_call_id": call_id,
        "tool_name": "Counter",
        "raw_args": json.dumps({"message": "Count", "blocking": False}),
        "scoped_history": [],
        "request_context": RuntimeContext(background_task_id=job_id).to_payload(),
    }
    runtime = ToolRuntimeContext(
        execution=ToolExecutionContext(call_id="message", parent_call_id="parent", root_call_id="parent"),
        conversation=ToolConversationContext(conversation_id=conv.id),
        identity=ToolPrincipalContext(tenant_id=get_current_tenant()),
    )
    create_part = db.create_conversation_part

    async def fail_query_write(part, **kwargs):
        if part.part_type == "user":
            raise RuntimeError("query write failed")
        return await create_part(part, **kwargs)

    await ExecutionService.start_execution_part(
        call_id=call_id,
        conversation_id=conv.id,
        tool_name="Counter",
        part_type="sub_agent_request",
        input_data={"message": "Count"},
        seq=await db.reserve_conversation_part_seq_block(conv.id, 1),
    )
    monkeypatch.setattr(db, "create_conversation_part", fail_query_write)
    try:
        with pytest.raises(RuntimeError, match="query write failed"):
            await continue_sub_agent(
                SubAgentJob(
                    task_id=job_id,
                    raw_status="completed",
                    job={"id": job_id, "status": "completed"},
                    conversation_id=conv.id,
                    tool_call_id=call_id,
                    tool_name="Counter",
                    root_call_id=None,
                    config=config,
                ),
                message="Continue",
                runtime=runtime,
                continue_after_reply=False,
            )
        assert await get_status(successor_id) is None
        assert await db.get_conversation_part(build_execution_part_id(conv.id, successor_call_id)) is None
    finally:
        await delete_job(successor_id)
        await ConversationService.delete_conversation(conv.id)
