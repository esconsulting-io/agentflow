from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from framework.batch.processor import BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS, process_async_job


class _FakeToolManager:
    def __init__(self, tool_by_name: dict[str, object]) -> None:
        self._tool_by_name = tool_by_name

    def get_tool(self, name: str):
        return self._tool_by_name.get(name)


class _FakeAgent:
    def __init__(self, *, name: str, tools: dict[str, object], sub_agents: dict[str, object]) -> None:
        self.name = name
        self.tool_manager = _FakeToolManager(tools)
        self._sub_agents = sub_agents


@pytest.mark.asyncio
async def test_process_async_job_dispatches_tool_run_from_persisted_payload():
    tool_obj = object()
    agent = _FakeAgent(name="MainAgent", tools={"search_web": tool_obj}, sub_agents={})
    payload = {
        "operation": "tool_async",
        "agent_id": "agent_db_1",
        "conversation_id": "conv_1",
        "message_id": "msg_1",
        "tool_call_id": "tool_call_1",
        "tool_name": "search_web",
        "parent_call_id": "parent_1",
        "root_call_id": "root_1",
        "raw_args": '{"query":"test","blocking":false}',
        "model_override": "openai/gpt-5.2",
        "temperature_override": 0.2,
        "request_context": {"client_timezone": "UTC"},
    }

    with (
        patch(
            "framework.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=agent),
        ),
        patch("framework.batch.processor.set_full_context") as set_full_context_mock,
        patch("framework.batch.processor.clear_context") as clear_context_mock,
        patch(
            "framework.batch.processor.process_tool_job",
            new=AsyncMock(return_value=None),
        ) as process_tool_job_mock,
    ):
        await process_async_job(
            job_id="job_tool_1",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id="auth0|user_123",
        )

    set_full_context_mock.assert_called_once_with(
        bearer_token=None,
        tenant_id="tenant_a",
        user_id="auth0|user_123",
        agent_id="agent_db_1",
    )
    process_tool_job_mock.assert_awaited_once_with(
        job_id="job_tool_1",
        tool_obj=tool_obj,
        raw_args='{"query":"test","blocking":false}',
        tool_call_id="tool_call_1",
        tool_name="search_web",
        conversation_id="conv_1",
        message_id="msg_1",
        parent_call_id="parent_1",
        root_call_id="root_1",
        model_override="openai/gpt-5.2",
        temperature_override=0.2,
        max_tokens_override=None,
        top_p_override=None,
        frequency_penalty_override=None,
        presence_penalty_override=None,
        reasoning_effort=None,
        request_context={"client_timezone": "UTC"},
        timeout_seconds=BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS,
    )
    clear_context_mock.assert_called_once()


@pytest.mark.asyncio
async def test_process_async_job_dispatches_sub_agent_run_from_persisted_payload():
    sub_agent = object()
    agent = _FakeAgent(name="MainAgent", tools={}, sub_agents={"MeetingsAgent": sub_agent})
    scoped_history = [{"role": "user", "content": "previous"}]
    payload = {
        "operation": "sub_agent_async",
        "agent_id": "agent_db_1",
        "conversation_id": "conv_2",
        "message_id": "msg_2",
        "tool_call_id": "sub_call_1",
        "tool_name": "MeetingsAgent",
        "parent_call_id": "parent_2",
        "root_call_id": "root_2",
        "raw_args": '{"message":"find meetings","blocking":false}',
        "scoped_history": scoped_history,
        "initial_seq": 77,
        "max_tokens_override": 321,
        "top_p_override": 0.55,
        "frequency_penalty_override": -0.25,
        "presence_penalty_override": 0.75,
        "reasoning_effort": "high",
        "request_context": {"client_timezone": "UTC"},
    }

    with (
        patch(
            "framework.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=agent),
        ),
        patch("framework.batch.processor.set_full_context") as set_full_context_mock,
        patch("framework.batch.processor.clear_context") as clear_context_mock,
        patch(
            "framework.batch.processor.process_sub_agent_job",
            new=AsyncMock(return_value=None),
        ) as process_sub_agent_job_mock,
    ):
        await process_async_job(
            job_id="job_sub_1",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id="auth0|user_456",
        )

    set_full_context_mock.assert_called_once_with(
        bearer_token=None,
        tenant_id="tenant_a",
        user_id="auth0|user_456",
        agent_id="agent_db_1",
    )
    process_sub_agent_job_mock.assert_awaited_once_with(
        job_id="job_sub_1",
        sub_agent=sub_agent,
        raw_args='{"message":"find meetings","blocking":false}',
        tool_call_id="sub_call_1",
        tool_name="MeetingsAgent",
        conversation_id="conv_2",
        message_id="msg_2",
        parent_call_id="parent_2",
        root_call_id="root_2",
        scoped_history=scoped_history,
        initial_seq=77,
        model_override=None,
        temperature_override=None,
        max_tokens_override=321,
        top_p_override=0.55,
        frequency_penalty_override=-0.25,
        presence_penalty_override=0.75,
        reasoning_effort="high",
        request_context={"client_timezone": "UTC"},
        timeout_seconds=BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS,
    )
    clear_context_mock.assert_called_once()
