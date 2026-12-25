"""Real PostgreSQL proof: continuation is atomic, isolated, and idempotent."""

import asyncio
from contextlib import asynccontextmanager
import dataclasses
from hashlib import sha256
import json
from types import SimpleNamespace
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
import pytest
import sqlalchemy as sa

from agentflow_core import conversation_part_store
from agentflow_core.agents.response_write_fences import bind_response_root, standalone_conversation_writer
from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.batch.job_cancellation import mark_cancelled
from agentflow_core.batch.job_store import (
    ASYNC_JOB_TERMINAL_STATUSES,
    create_job,
    delete_job,
    get_status,
    mark_completed,
    mark_failed,
    mark_processing,
)
from agentflow_core.bundled.tools.internal.background_sub_agents import get_agent_progress, message_sub_agent
from agentflow_core.cancellation import cancel_call, wait_for_call_inactive
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.context.tool_context import clear_context, get_user_id, set_tool_approval_policies
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import get_async_session, get_current_tenant, get_database
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.database.job_control.job_identity import sub_agent_async_job_id
from agentflow_core.database.migration_models import ConversationGrant
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution.runtime_partition import bound_scope_partition
from agentflow_core.execution_contract import build_execution_part_id, build_execution_response_part_id
from agentflow_core.job_admission import JobMetadata
from agentflow_core.models.approval_models import ApprovalStatus
from agentflow_core.models.executable import Event, EventType
from agentflow_core.observability.usage_context import get_agent_id
from agentflow_core.tools import executable_approval
from agentflow_core.tools.approval_manager import get_approval_manager
from agentflow_core.tools.runtime_context import (
    ToolConversationContext,
    ToolExecutionContext,
    ToolPrincipalContext,
    ToolRuntimeContext,
)
from agentflow_core.workers.background_execution import (
    _approved_sub_agent_runner,
    _stored_sub_agent_arguments,
    _validate_sub_agent_approval_arguments,
    process_sub_agent_job,
)
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy


@asynccontextmanager
async def _parent_turn(conversation_id: str, call_id: str):
    """Actual caller admission for live approval/continuation writes, never a worker claim."""
    async with standalone_conversation_writer(
        conversation_id=conversation_id,
        call_id=call_id,
        parent_call_id=None,
        user_id=get_user_id(),
        message_id=None,
        agent_id=get_agent_id(),
    ) as run:
        assert run is not None
        with bind_response_root(call_id):
            yield
            assert await settle_conversation_run(run_id=run.id, status="completed", error_info=None) is None


async def _delete_owned_job_after_drain(job_id: str) -> None:
    job = await get_status(job_id)
    if job is not None and job["status"] not in ASYNC_JOB_TERMINAL_STATUSES:
        await cancel_call(job_id, tenant=get_current_tenant(), user_id=job["created_by_user_id"])
        await mark_cancelled(job_id)
        assert await wait_for_call_inactive(job_id, timeout=5, require_visibility=True)
    await delete_job(job_id)


class _Handoff(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticket_id: str


class _HandoffChild(SubAgent):
    _sub_agent_definition = dataclasses.replace(SubAgent._sub_agent_definition, input_model=_Handoff)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("terminal_status", "terminal_outcome"),
    [("completed", None), ("failed", "incomplete"), ("failed", None), ("cancelled", None)],
)
async def test_competing_continuations_keep_one_successor_and_own_history(
    owned_agent_runtime, monkeypatch, terminal_status, terminal_outcome
):
    tenant = get_current_tenant()
    user_id = owned_agent_runtime.identity.user_id
    parent_agent_id = owned_agent_runtime.identity.agent_id
    set_full_context_fixture(bearer_token=None, tenant_id=tenant, user_id=user_id, agent_id=parent_agent_id)
    set_tool_approval_policies("always")
    conv = await ConversationService.create_conversation(
        title="Background continuation regression", owner_user_id=user_id, agent_id=parent_agent_id
    )
    db = await get_database()
    call_id = f"child_{uuid4().hex}"
    job_id = sub_agent_async_job_id(conv.id, call_id)
    runtime = ToolRuntimeContext(
        memory_enabled=True,
        memory_policy=None,
        execution=ToolExecutionContext(call_id="message", parent_call_id="parent_next", root_call_id="parent_next"),
        conversation=ToolConversationContext(conversation_id=conv.id),
        identity=ToolPrincipalContext(tenant_id=tenant, user_id=user_id, agent_id=parent_agent_id),
    )
    config = {
        "agent_id": parent_agent_id,
        "parent_call_id": "parent",
        "root_call_id": "parent",
        "conversation_id": conv.id,
        "tool_call_id": call_id,
        "tool_name": "Counter",
        "raw_args": json.dumps({"ticket_id": "ticket-6", "blocking": False}),
        "scoped_history": [{"role": "user", "content": "Earlier round: 4"}],
        "request_context": RuntimeContext(memory_enabled=True, background_task_id=job_id).to_payload(),
    }
    successor_id = sub_agent_async_job_id(conv.id, f"continue_{sha256(job_id.encode()).hexdigest()[:32]}")
    second_successor_id = None
    try:
        await create_job(
            job_id,
            user_id,
            [],
            JobMetadata(
                operation="sub_agent_async",
                config=config,
                model_policy_overlay=None,
                runtime_scope_snapshot=None,
            ),
        )
        seq = await ConversationPartStore(db).reserve_conversation_part_seq_block(conv.id, 4)
        for scope, text, offset in [(call_id, "Reached 5 of 6", 0), ("unrelated", "OTHER CHILD SECRET", 1)]:
            await insert_historical_conversation_parts(
                ConversationPartData(
                    id=f"seg_{scope}",
                    conversation_id=conv.id,
                    part_type="agent_text",
                    call_id=scope,
                    parent_call_id=scope,
                    root_call_id="parent",
                    content=text,
                    seq=seq + offset,
                    status="completed",
                )
            )
        async with _parent_turn(conv.id, "parent"):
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
                    persisted = await ConversationPartReadStore(db).get_conversation_part(
                        build_execution_part_id(conv.id, call_id)
                    )
                    assert persisted.input_data["ticket_id"] == "approved-ticket"
                    yield Event.end(call_id=call_id, result="Reached 5 of 6")

                monkeypatch.setattr(child, "execute_as_tool", execute_approved)
                # The approval card reaches the chat owner; this harness has no live client or delegated principal.
                monkeypatch.setattr(executable_approval, "approval_can_reach_approver", lambda **_: True)
                async for event in _approved_sub_agent_runner(
                    sub_agent=child,
                    approval_config=ApprovalConfig(timeout_seconds=30),
                    tool_args=_stored_sub_agent_arguments(child, tool_name="Counter", raw_args=config["raw_args"]),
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

        progress = await get_agent_progress(job_id, runtime=runtime)
        assert progress["status"] == terminal_status
        if terminal_outcome == "incomplete":
            assert progress["terminal_outcome"] == "incomplete"
            assert progress["stop_reason"] == "max_turns" and progress["truncated"] is True
        else:
            assert "terminal_outcome" not in progress

        if terminal_status == "cancelled":
            with pytest.raises(ToolError) as rejected:
                await message_sub_agent(job_id, "Continue", runtime=runtime)
            assert rejected.value.error_type == "TASK_NOT_RUNNING"
            assert await get_status(successor_id) is None
            assert (await get_status(job_id))["status"] == terminal_status
            return

        async with _parent_turn(conv.id, "parent_next"):
            attempts = await asyncio.gather(
                *(message_sub_agent(job_id, "Finish round 6", runtime=runtime) for _ in range(2)),
                return_exceptions=True,
            )
            accepted = [result for result in attempts if isinstance(result, dict)]
            assert len(accepted) == 2, attempts
            assert accepted[0]["task_id"] == job_id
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
            part = await ConversationPartReadStore(db).get_conversation_part(
                build_execution_part_id(conv.id, successor_call_id)
            )
            assert part is not None and part.status == "queued"
            assert part.extra_metadata["continued_from_task_id"] == job_id
            assert part.display_metadata == {"display_name": "Relay counter", "icon": "keyword-tag"}
            assert (await get_status(job_id))["status"] == terminal_status
            delegated = await ConversationPartReadStore(db).get_conversation_part(f"dq_{successor_call_id}")
            assert delegated is not None and delegated.content == "Finish round 6"
            assert delegated.parent_call_id == successor_call_id
            pending = await ConversationService.get_pending_conversation_inputs(
                conv.id,
                successor_call_id,
                exclude_part_ids={delegated.id},
            )
            assert [part.content for part in pending] == ["Finish round 6"]
            assert delegated.extra_metadata["message_kind"] == "parent_agent_message"
            assert resumed["initial_seq"] > delegated.seq > part.seq
            next_reserved = await ConversationPartStore(db).reserve_conversation_part_seq_block(conv.id, 1)
            assert next_reserved >= part.seq + conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE
            # Business terminal fixture for another continuation; this asserts no worker execution.
            await ExecutionService.complete_execution_part(
                build_execution_part_id(conv.id, successor_call_id),
                output_data={"result": "Finished round 6"},
                status="completed",
            )
            ownership = await mark_processing(successor_id)
            assert ownership is not None
            await mark_completed(ownership)
            successor = await get_status(successor_id)
            second = await message_sub_agent(job_id, "Report the final count", runtime=runtime)
            assert second["task_id"] == job_id
            second_call_id = f"continue_{sha256(successor_id.encode()).hexdigest()[:32]}"
            second_successor_id = sub_agent_async_job_id(conv.id, second_call_id)
            second_job = await get_status(second_successor_id)
            second_history = json.dumps(second_job["metadata"]["config"]["scoped_history"])
            assert "Finish round 6" in second_history
            assert "Reached 5 of 6" in second_history and "Earlier round: 4" in second_history
    finally:
        if second_successor_id:
            await _delete_owned_job_after_drain(second_successor_id)
        if successor_id:
            await _delete_owned_job_after_drain(successor_id)
        await _delete_owned_job_after_drain(job_id)
        await ConversationService.delete_conversation(conv.id)
        clear_context()


class _RecordingChild(SubAgent):
    """A default-schema child whose turns are recorded instead of sent to a provider."""

    def __init__(self, name: str):
        super().__init__(name=name, description="Records the delegations that reach it")
        self.runs: list[dict] = []

    async def run(self, input: str, **kwargs):  # type: ignore[override]
        self.runs.append({"input": input, **kwargs})
        yield Event.end(call_id=str(kwargs["call_id"]), result=f"ack: {input}")


@pytest.mark.asyncio
async def test_approval_gated_continuation_of_an_attempt_stored_with_a_model_argument_runs(
    owned_agent_runtime, monkeypatch
):
    """Fails when continuing a finished attempt whose stored arguments carry ``model``, ``reasoning`` or the retired
    ``completion_mode`` is refused at approval instead of running on the model its job configuration saved, with
    those arguments left out."""
    use_tenant_model_policy(
        monkeypatch,
        platform_model_policy(
            enabled={"openai/gpt-5.4-mini"},
            default_model="openai/gpt-5.4-mini",
        ),
    )
    tenant = get_current_tenant()
    user_id = owned_agent_runtime.identity.user_id
    parent_agent_id = owned_agent_runtime.identity.agent_id
    set_full_context_fixture(bearer_token=None, tenant_id=tenant, user_id=user_id, agent_id=parent_agent_id)
    set_tool_approval_policies("always")
    conv = await ConversationService.create_conversation(
        title="Stored model argument continuation", owner_user_id=user_id, agent_id=parent_agent_id
    )
    db = await get_database()
    call_id = f"child_{uuid4().hex}"
    job_id = sub_agent_async_job_id(conv.id, call_id)
    successor_call_id = f"continue_{sha256(job_id.encode()).hexdigest()[:32]}"
    successor_id = sub_agent_async_job_id(conv.id, successor_call_id)
    stored_arguments = {
        "message": "Count to six",
        "model": "openai/gpt-5.4-mini",
        "reasoning": {"mode": "effort", "effort": "high"},
        "blocking": False,
        "completion_mode": "automatic",
    }
    runtime = ToolRuntimeContext(
        memory_enabled=True,
        memory_policy=None,
        execution=ToolExecutionContext(call_id="message", parent_call_id="parent_next", root_call_id="parent_next"),
        conversation=ToolConversationContext(conversation_id=conv.id),
        identity=ToolPrincipalContext(tenant_id=tenant, user_id=user_id, agent_id=parent_agent_id),
    )
    try:
        await create_job(
            job_id,
            user_id,
            [],
            JobMetadata(
                operation="sub_agent_async",
                config={
                    "agent_id": parent_agent_id,
                    "parent_call_id": "parent",
                    "root_call_id": "parent",
                    "conversation_id": conv.id,
                    "tool_call_id": call_id,
                    "tool_name": "Counter",
                    "raw_args": json.dumps(stored_arguments),
                    "model": "openai/gpt-5.4-mini",
                    "scoped_history": [],
                    "request_context": RuntimeContext(memory_enabled=True, background_task_id=job_id).to_payload(),
                },
                model_policy_overlay=None,
                runtime_scope_snapshot=None,
            ),
        )
        seq = await ConversationPartStore(db).reserve_conversation_part_seq_block(conv.id, 1)
        async with _parent_turn(conv.id, "parent"):
            await ExecutionService.start_execution_part(
                call_id=call_id,
                conversation_id=conv.id,
                tool_name="Counter",
                part_type="sub_agent_request",
                input_data=stored_arguments,
                parent_call_id="parent",
                root_call_id="parent",
                seq=seq,
            )
            await ExecutionService.complete_execution_part(
                build_execution_part_id(conv.id, call_id), output_data={"result": "Reached 5 of 6"}, status="completed"
            )
            ownership = await mark_processing(job_id)
            assert ownership is not None
            await mark_completed(ownership)

        child = _RecordingChild("Counter")
        monkeypatch.setattr(executable_approval, "approval_can_reach_approver", lambda **_: True)
        async with _parent_turn(conv.id, "parent_next"):
            accepted = await message_sub_agent(job_id, "Finish round 6", runtime=runtime)
            assert accepted["task_id"] == job_id
            resumed = (await get_status(successor_id))["metadata"]["config"]
            async for event in _approved_sub_agent_runner(
                sub_agent=child,
                approval_config=ApprovalConfig(timeout_seconds=30),
                tool_args=_stored_sub_agent_arguments(child, tool_name="Counter", raw_args=resumed["raw_args"]),
                tool_call_id=successor_call_id,
                tool_name="Counter",
                conversation_id=conv.id,
                message_id=None,
                parent_call_id="parent_next",
                root_call_id="parent_next",
                cancellation_token=asyncio.Event(),
                runner_kwargs={"model": resumed["model"]},
                unattended=False,
                continuation_message=resumed["continuation_message"],
            ):
                if event.type == EventType.APPROVAL_REQUIRED:
                    # Retired model/reasoning controls stay out of approval and execution.
                    assert set(event.content["arguments"]) == {"message", "blocking"}
                    await get_approval_manager().respond_to_approval(
                        event.content["id"], ApprovalStatus.APPROVED, user_id
                    )

        (run,) = child.runs
        assert (run["input"], run["model"], run["reasoning"]) == ("Finish round 6", None, None)
        persisted = await ConversationPartReadStore(db).get_conversation_part(
            build_execution_part_id(conv.id, successor_call_id)
        )
        assert persisted.input_data == {"message": "Count to six", "blocking": False}
    finally:
        await _delete_owned_job_after_drain(successor_id)
        await _delete_owned_job_after_drain(job_id)
        await ConversationService.delete_conversation(conv.id)
        clear_context()


@pytest.mark.asyncio
async def test_continuation_without_approval_briefs_the_child_with_only_its_stored_message(
    owned_agent_runtime, monkeypatch
):
    """Fails when continuing, without approval, a finished attempt whose stored arguments carry the retired
    ``completion_mode`` hands the child anything but its delegated message."""
    use_tenant_model_policy(
        monkeypatch,
        platform_model_policy(
            enabled={"openai/gpt-5.4-mini"},
            default_model="openai/gpt-5.4-mini",
        ),
    )
    tenant = get_current_tenant()
    user_id = owned_agent_runtime.identity.user_id
    parent_agent_id = owned_agent_runtime.identity.agent_id
    set_full_context_fixture(bearer_token=None, tenant_id=tenant, user_id=user_id, agent_id=parent_agent_id)
    set_tool_approval_policies("never")
    conv = await ConversationService.create_conversation(
        title="Stored completion mode continuation", owner_user_id=user_id, agent_id=parent_agent_id
    )
    db = await get_database()
    call_id = f"child_{uuid4().hex}"
    job_id = sub_agent_async_job_id(conv.id, call_id)
    successor_call_id = f"continue_{sha256(job_id.encode()).hexdigest()[:32]}"
    successor_id = sub_agent_async_job_id(conv.id, successor_call_id)
    stored_arguments = {"message": "Count to six", "blocking": False, "completion_mode": "automatic"}
    runtime = ToolRuntimeContext(
        memory_enabled=True,
        memory_policy=None,
        execution=ToolExecutionContext(call_id="message", parent_call_id="parent_next", root_call_id="parent_next"),
        conversation=ToolConversationContext(conversation_id=conv.id),
        identity=ToolPrincipalContext(tenant_id=tenant, user_id=user_id, agent_id=parent_agent_id),
    )
    try:
        await create_job(
            job_id,
            user_id,
            [],
            JobMetadata(
                operation="sub_agent_async",
                config={
                    "agent_id": parent_agent_id,
                    "parent_call_id": "parent",
                    "root_call_id": "parent",
                    "conversation_id": conv.id,
                    "tool_call_id": call_id,
                    "tool_name": "Counter",
                    "raw_args": json.dumps(stored_arguments),
                    "selected_tools": [],
                    "scoped_history": [],
                    "depth": 1,
                    "request_context": RuntimeContext(memory_enabled=True, background_task_id=job_id).to_payload(),
                },
                model_policy_overlay=None,
                runtime_scope_snapshot=None,
            ),
        )
        seq = await ConversationPartStore(db).reserve_conversation_part_seq_block(conv.id, 1)
        async with _parent_turn(conv.id, "parent"):
            await ExecutionService.start_execution_part(
                call_id=call_id,
                conversation_id=conv.id,
                tool_name="Counter",
                part_type="sub_agent_request",
                input_data=stored_arguments,
                parent_call_id="parent",
                root_call_id="parent",
                seq=seq,
            )
            await ExecutionService.complete_execution_part(
                build_execution_part_id(conv.id, call_id), output_data={"result": "Reached 5 of 6"}, status="completed"
            )
            ownership = await mark_processing(job_id)
            assert ownership is not None
            await mark_completed(ownership)

        child = _RecordingChild("Counter")
        async with _parent_turn(conv.id, "parent_next"):
            accepted = await message_sub_agent(job_id, "Finish round 6", runtime=runtime)
            assert accepted["task_id"] == job_id
        resumed = (await get_status(successor_id))["metadata"]["config"]
        assert resumed["continuation_approval_policy"] == "never"
        assert json.loads(resumed["raw_args"]) == stored_arguments
        await process_sub_agent_job(
            successor_id,
            sub_agent=child,
            raw_args=resumed["raw_args"],
            continuation_message=resumed["continuation_message"],
            tool_call_id=resumed["tool_call_id"],
            tool_name=resumed["tool_name"],
            conversation_id=resumed["conversation_id"],
            message_id=resumed["message_id"],
            parent_call_id=resumed["parent_call_id"],
            root_call_id=resumed["root_call_id"],
            scoped_history=resumed["scoped_history"],
            selected_tools=resumed["selected_tools"],
            depth=resumed["depth"],
            initial_seq=resumed.get("initial_seq"),
        )

        (run,) = child.runs
        assert run["input"] == "Finish round 6"
        assert run["selected_tools"] == []
    finally:
        await _delete_owned_job_after_drain(successor_id)
        await _delete_owned_job_after_drain(job_id)
        await ConversationService.delete_conversation(conv.id)
        clear_context()


@pytest.mark.asyncio
async def test_continuation_rolls_back_job_and_request_when_query_persistence_fails(owned_agent_runtime, monkeypatch):
    user_id = owned_agent_runtime.identity.user_id
    parent_agent_id = owned_agent_runtime.identity.agent_id
    conv = await ConversationService.create_conversation(
        title="Continuation rollback regression", owner_user_id=user_id, agent_id=parent_agent_id
    )
    db = await get_database()
    call_id = f"child_{uuid4().hex}"
    job_id = sub_agent_async_job_id(conv.id, call_id)
    successor_call_id = f"continue_{sha256(job_id.encode()).hexdigest()[:32]}"
    successor_id = sub_agent_async_job_id(conv.id, successor_call_id)
    config = {
        "agent_id": parent_agent_id,
        "parent_call_id": "parent",
        "root_call_id": "parent",
        "conversation_id": conv.id,
        "tool_call_id": call_id,
        "tool_name": "Counter",
        "raw_args": json.dumps({"message": "Count", "blocking": False}),
        "scoped_history": [],
        "request_context": RuntimeContext(memory_enabled=True, background_task_id=job_id).to_payload(),
    }
    runtime = ToolRuntimeContext(
        memory_enabled=True,
        memory_policy=None,
        execution=ToolExecutionContext(call_id="message", parent_call_id="parent_next", root_call_id="parent_next"),
        conversation=ToolConversationContext(conversation_id=conv.id),
        identity=ToolPrincipalContext(tenant_id=get_current_tenant(), user_id=user_id, agent_id=parent_agent_id),
    )
    create_part = ConversationPartStore.create_conversation_part

    async def fail_query_write(store, part, **kwargs):
        if part.part_type == "user":
            raise RuntimeError("query write failed")
        return await create_part(store, part, **kwargs)

    await insert_historical_conversation_parts(
        ConversationPartData(
            id=build_execution_part_id(conv.id, call_id),
            conversation_id=conv.id,
            call_id=call_id,
            tool_name="Counter",
            part_type="sub_agent_request",
            input_data={"message": "Count"},
            parent_call_id="parent",
            root_call_id="parent",
            status="completed",
            seq=await ConversationPartStore(db).reserve_conversation_part_seq_block(conv.id, 1),
        )
    )
    await create_job(
        job_id,
        user_id,
        [],
        JobMetadata(
            operation="sub_agent_async",
            config=config,
            model_policy_overlay=None,
            runtime_scope_snapshot=None,
        ),
    )
    ownership = await mark_processing(job_id)
    assert ownership is not None
    assert await mark_completed(ownership)
    predecessor = await get_status(job_id)
    assert predecessor is not None and predecessor["status"] == "completed"
    monkeypatch.setattr(ConversationPartStore, "create_conversation_part", fail_query_write)
    try:
        async with _parent_turn(conv.id, "parent_next"):
            with pytest.raises(RuntimeError, match="query write failed"):
                await message_sub_agent(job_id, "Continue", runtime=runtime)
        assert await get_status(successor_id) is None
        assert (
            await ConversationPartReadStore(db).get_conversation_part(
                build_execution_part_id(conv.id, successor_call_id)
            )
            is None
        )
    finally:
        await _delete_owned_job_after_drain(successor_id)
        await _delete_owned_job_after_drain(job_id)
        await ConversationService.delete_conversation(conv.id)


@pytest.mark.asyncio
async def test_continuation_rechecks_current_editor_scope_before_exposing_or_copying_history(owned_agent_runtime):
    """Revoked grants/foreign invocations cannot read history, launch a successor, or discover task IDs."""
    tenant = get_current_tenant()
    actor = owned_agent_runtime.identity.user_id
    parent_agent_id = owned_agent_runtime.identity.agent_id
    owner = canonical_test_user_id(f"continuation-owner-{uuid4().hex}")
    set_full_context_fixture(None, tenant, actor, agent_id=parent_agent_id)
    set_tool_approval_policies("always")
    partition = f"continuation:{uuid4().hex}"
    try:
        with bound_scope_partition(partition):
            conv = await ConversationService.create_conversation(owner_user_id=owner, agent_id=parent_agent_id)
            db = await get_database()
            call_id, root, parent = (f"{name}_{uuid4().hex}" for name in ("child", "root", "manager"))
            task_id = sub_agent_async_job_id(conv.id, call_id)
            successor_call_id = f"continue_{sha256(task_id.encode()).hexdigest()[:32]}"
            successor_id = sub_agent_async_job_id(conv.id, successor_call_id)
            runtime = ToolRuntimeContext(
                memory_enabled=True,
                memory_policy=None,
                execution=ToolExecutionContext(call_id="message", parent_call_id=parent, root_call_id=root),
                conversation=ToolConversationContext(conversation_id=conv.id),
                identity=ToolPrincipalContext(tenant_id=tenant, user_id=actor, agent_id=parent_agent_id),
            )
            config = {
                "agent_id": parent_agent_id,
                "parent_call_id": parent,
                "root_call_id": root,
                "conversation_id": conv.id,
                "tool_call_id": call_id,
                "tool_name": "Counter",
                "scoped_history": [{"role": "user", "content": "PRIVATE RETAINED HISTORY"}],
                "request_context": RuntimeContext(memory_enabled=True, background_task_id=task_id).to_payload(),
            }
            await create_job(
                task_id,
                actor,
                [],
                JobMetadata(
                    operation="sub_agent_async",
                    config=config,
                    model_policy_overlay=None,
                    runtime_scope_snapshot=None,
                ),
            )
            seq = await ConversationPartStore(db).reserve_conversation_part_seq_block(conv.id, 1)
            request_id = build_execution_part_id(conv.id, call_id)
            await insert_historical_conversation_parts(
                ConversationPartData(
                    id=request_id,
                    conversation_id=conv.id,
                    call_id=call_id,
                    tool_name="Counter",
                    part_type="sub_agent_request",
                    input_data={"ticket_id": "approved-ticket", "blocking": False},
                    parent_call_id=parent,
                    root_call_id=root,
                    status="completed",
                    seq=seq,
                ),
                ConversationPartData(
                    id=build_execution_response_part_id(request_id),
                    conversation_id=conv.id,
                    call_id=call_id,
                    tool_name="Counter",
                    part_type="sub_agent_response",
                    parent_call_id=parent,
                    root_call_id=root,
                    output_data={"result": "Finished the selected private task"},
                    status="completed",
                    seq=seq + 1,
                ),
            )
            # Keep an identically scoped runnable task so every rejection also tests the discovery catalog.
            runnable_call = f"runnable_{uuid4().hex}"
            runnable_id = sub_agent_async_job_id(conv.id, runnable_call)
            await create_job(
                runnable_id,
                actor,
                [],
                JobMetadata(
                    operation="sub_agent_async",
                    config={**config, "tool_call_id": runnable_call},
                    model_policy_overlay=None,
                    runtime_scope_snapshot=None,
                ),
            )
            # JSON numbers must not become apparently valid task coordinates through SQL text extraction.
            for field in ("tool_name", "tool_call_id"):
                malformed_call = f"malformed_{uuid4().hex}"
                await create_job(
                    sub_agent_async_job_id(conv.id, malformed_call),
                    actor,
                    [],
                    JobMetadata(
                        operation="sub_agent_async",
                        config={**config, "tool_call_id": malformed_call, field: 123},
                        model_policy_overlay=None,
                        runtime_scope_snapshot=None,
                    ),
                )
            ownership = await mark_processing(task_id)
            assert ownership is not None
            await mark_completed(ownership)
            baseline = await get_status(task_id)
            grant_id = f"grant_{uuid4().hex}"

            async def grant(level):
                async with get_async_session() as session, session.begin():
                    await session.execute(sa.delete(ConversationGrant).where(ConversationGrant.id == grant_id))
                    if level:
                        session.add(
                            ConversationGrant(
                                id=grant_id,
                                conversation_id=conv.id,
                                grantee_type="user",
                                grantee_id=actor,
                                access_level=level,
                                granted_by_user_id=owner,
                            )
                        )

            async def rejected(caller):
                before = await ConversationPartReadStore(db).get_conversation_parts(conv.id)
                statements = []

                def record(_conn, _cursor, statement, *_args):
                    statements.append(statement)

                sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
                try:
                    with pytest.raises(ToolError) as caught:
                        await message_sub_agent(task_id, "Copy private history", runtime=caller)
                finally:
                    sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)
                assert len(statements) == 2
                assert caught.value.error_type == "TASK_NOT_FOUND"
                assert caught.value.details["available_tasks"] == []
                assert caught.value.details["available_tasks_total"] == 0
                assert await get_status(successor_id) is None
                assert await get_status(task_id) == baseline
                assert [p.id for p in await ConversationPartReadStore(db).get_conversation_parts(conv.id)] == [
                    p.id for p in before
                ]

            await rejected(runtime)  # No grant.
            await grant("viewer")
            await rejected(runtime)
            await grant("editor")
            with pytest.raises(ToolError) as available:
                await message_sub_agent("Counter", "Exact task id required", runtime=runtime)
            assert available.value.details["available_tasks"] == [{"task_id": runnable_id, "tool_name": "Counter"}]
            assert available.value.details["available_tasks_total"] == 1
            with bound_scope_partition("foreign-partition"):
                await rejected(runtime)
            foreign_tenant = ToolRuntimeContext(
                memory_enabled=True,
                memory_policy=None,
                execution=runtime.execution,
                conversation=runtime.conversation,
                identity=ToolPrincipalContext(tenant_id="foreign-tenant", user_id=actor, agent_id=parent_agent_id),
            )
            await rejected(foreign_tenant)
            for caller_parent, caller_root in [("sibling", root), (parent, "foreign-root"), (root, root)]:
                await rejected(
                    ToolRuntimeContext(
                        memory_enabled=True,
                        memory_policy=None,
                        execution=ToolExecutionContext(
                            call_id="message", parent_call_id=caller_parent, root_call_id=caller_root
                        ),
                        conversation=runtime.conversation,
                        identity=runtime.identity,
                    )
                )
            await grant(None)
            await rejected(runtime)  # Current revocation, despite original ownership of the job.
            await grant("editor")
            async with _parent_turn(conv.id, root):
                accepted = await message_sub_agent(task_id, "Continue with current approval", runtime=runtime)
            assert accepted["task_id"] == task_id
            successor = await get_status(successor_id)
            resumed = successor["metadata"]["config"]
            assert resumed["parent_call_id"] == parent and resumed["root_call_id"] == root
            assert resumed["continuation_approval_policy"] == "always"
            assert resumed["scoped_history"][0] == config["scoped_history"][0]
            retained = await get_status(task_id)
            assert retained["status"] == baseline["status"]
            assert retained["metadata"]["config"]["current_task_id"] == successor_id
    finally:
        clear_context()
