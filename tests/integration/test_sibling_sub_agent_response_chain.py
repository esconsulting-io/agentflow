"""Sibling background sub-agent invocations never share a native response chain.

Two background invocations of the same sub-agent dispatched in one parent turn
each start from the same scoped-history snapshot. A Responses API chain belongs
to the invocation that produced it: the second sibling's first request must not
continue the first sibling's ``previous_response_id``.

Real PostgreSQL conversation metadata and the real ``Agent._do`` response-chain
path under an admitted parent turn, with the LLM service substituted at its provider
boundary. Direct child invocation retains ``blocking=False``; this is not proof of
queued-worker claiming or background-job lifetime.
"""

from __future__ import annotations

import uuid

import pytest

from framework.agents.sub_agent import SubAgent
from framework.database.connection import get_database
from framework.execution.runtime_partition import bound_scope_partition
from framework.models.executable import EventType
from framework.services.conversation_root_turn_service import bind_root_turn
from framework.services.conversation_service import ConversationService
from framework.services.execution_service import ExecutionService
from framework.services.service_registry import ServiceRegistry
from framework.utils.async_tasks import drain_background_tasks
from framework.utils.conversation_serializer import hold_root_turn
from framework.utils.kwargs_utils import build_call_id
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.sub_agents]


class _ResponsesLLMService(MockLLMService):
    """Records each request's ``previous_response_id`` and returns a fresh response id."""

    def __init__(self):
        super().__init__(responses=["Done."] * 4)
        self.requests: list[tuple[str, str | None]] = []

    async def create_response(self, *args, response_metadata: dict, **kwargs):
        response_id = f"resp_{uuid.uuid4().hex}"
        self.requests.append((response_id, response_metadata.get("previous_response_id")))
        response_metadata["response_id"] = response_id
        return await super().create_response(*args, **kwargs)


async def _run_sibling_invocation(
    sub_agent: SubAgent, *, call_id: str, conversation_id: str, parent_call_id: str, user_id: str
):
    """Invoke a child under its actual parent writer, without claiming a queued worker."""
    request_seq = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1)
    await ExecutionService.start_execution_part(
        call_id,
        conversation_id,
        sub_agent.name,
        "sub_agent_request",
        {"message": "Summarize the account.", "blocking": False},
        parent_call_id=parent_call_id,
        root_call_id=parent_call_id,
        seq=request_seq,
    )
    events = [
        event
        async for event in sub_agent.execute_as_tool(
            message="Summarize the account.",
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=parent_call_id,
            stream=False,
            verbose=False,
            conversation_id=conversation_id,
            user_id=user_id,
            conversation_history=[],
            history_preloaded=True,
            blocking=False,
        )
    ]
    errors = [event for event in events if event.type == EventType.ERROR]
    assert not errors, errors
    await drain_background_tasks(timeout=30)


@pytest.mark.asyncio
async def test_sibling_background_invocations_do_not_chain_onto_each_other(funded_agent_runtime, monkeypatch):
    """Fails if the second sibling's first request carries the first sibling's response id."""
    state = funded_agent_runtime
    llm_service = _ResponsesLLMService()
    monkeypatch.setitem(ServiceRegistry._services, "llm_service", llm_service)
    child_config = await (await get_database()).get_agent_by_name(state.child_name)
    assert child_config is not None
    sub_agent = SubAgent(config=child_config)
    parent_call_id = build_call_id("parent_turn")
    with bound_scope_partition(state.partition):
        run = await ConversationService.create_run(
            conversation_id=state.cid, root_call_id=parent_call_id, user_id=state.owner, message_id=None
        )
        async with hold_root_turn(tenant_id=state.tenant, conversation_id=state.cid, run_id=run.id) as lease:
            with bind_root_turn(lease):
                try:
                    # Both children receive the same explicit history snapshot on the same instance.
                    for sibling in ("sibling_a", "sibling_b"):
                        await _run_sibling_invocation(
                            sub_agent,
                            call_id=build_call_id(sibling),
                            conversation_id=state.cid,
                            parent_call_id=parent_call_id,
                            user_id=state.owner,
                        )
                except BaseException:
                    settled = await ConversationService.finalize_run(run.id, status="failed")
                    assert settled is not None and (settled.id, settled.status) == (run.id, "failed")
                    raise
                else:
                    settled = await ConversationService.finalize_run(run.id, status="completed")
                    assert settled is not None and (settled.id, settled.status) == (run.id, "completed")

    assert len(llm_service.requests) == 2, llm_service.requests
    (first_response_id, first_previous_id), (_, second_previous_id) = llm_service.requests
    assert first_previous_id is None
    assert second_previous_id != first_response_id, (
        "second sibling's first request continued the first sibling's native response chain"
    )
    assert second_previous_id is None
