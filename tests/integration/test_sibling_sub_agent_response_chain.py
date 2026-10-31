"""Sibling background sub-agent invocations never share a native response chain.

Two background invocations of the same sub-agent dispatched in one parent turn
each start from the same scoped-history snapshot. A Responses API chain belongs
to the invocation that produced it: the second sibling's first request must not
continue the first sibling's ``previous_response_id``.

Real PostgreSQL conversation metadata and the real ``Agent._do`` response-chain
path; only the LLM service is substituted at the provider boundary.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest

from framework.agents.sub_agent import SubAgent
from framework.models.agent_models import AgentConfig
from framework.models.executable import EventType
from framework.services.conversation_service import ConversationService
from framework.services.service_registry import ServiceRegistry
from framework.utils.async_tasks import drain_background_tasks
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


async def _run_background_invocation(sub_agent: SubAgent, *, call_id: str, conversation_id: str, parent_call_id: str):
    """Drive the child exactly as ``process_sub_agent_job`` runs a queued background invocation."""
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
            conversation_history=[],
            blocking=False,
        )
    ]
    errors = [event for event in events if event.type == EventType.ERROR]
    assert not errors, errors
    await drain_background_tasks(timeout=30)


@pytest.mark.asyncio
@pytest.mark.usefixtures("requires_database")
async def test_sibling_background_invocations_do_not_chain_onto_each_other(monkeypatch):
    """Fails if the second sibling's first request carries the first sibling's response id."""
    llm_service = _ResponsesLLMService()
    monkeypatch.setitem(ServiceRegistry._services, "llm_service", llm_service)
    sub_agent = SubAgent(
        config=AgentConfig(
            id=f"sibling_chain_{uuid.uuid4().hex}",
            name="SiblingChainAgent",
            enable_reflection=False,
            llm_config={"model": "openai/gpt-5.4"},
        )
    )
    conversation = await ConversationService.create_conversation(title="Sibling response chains")
    parent_call_id = build_call_id("parent_turn")
    first_answered = asyncio.Event()

    async def first_sibling():
        await _run_background_invocation(
            sub_agent,
            call_id=build_call_id("sibling_a"),
            conversation_id=conversation.id,
            parent_call_id=parent_call_id,
        )
        first_answered.set()

    async def second_sibling():
        await first_answered.wait()
        await _run_background_invocation(
            sub_agent,
            call_id=build_call_id("sibling_b"),
            conversation_id=conversation.id,
            parent_call_id=parent_call_id,
        )

    try:
        await asyncio.gather(first_sibling(), second_sibling())
    finally:
        await ConversationService.delete_conversation(conversation.id)

    assert len(llm_service.requests) == 2, llm_service.requests
    (first_response_id, first_previous_id), (_, second_previous_id) = llm_service.requests
    assert first_previous_id is None
    assert second_previous_id != first_response_id, (
        "second sibling's first request continued the first sibling's native response chain"
    )
    assert second_previous_id is None
