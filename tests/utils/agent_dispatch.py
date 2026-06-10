from __future__ import annotations

from collections.abc import AsyncIterator
import json
from typing import Any

from framework.agents.agent import Agent
from framework.agents.tool_executor import ToolExecutor
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import Event, ExecutionContext
from framework.tools.tool import Tool
from framework.utils.kwargs_utils import build_call_id


def _tool_call(name: str, arguments: dict[str, Any], call_id: str | None = None) -> dict[str, Any]:
    return {
        "id": call_id or build_call_id(f"tool_{name}"),
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(arguments),
        },
    }


async def execute_agent_tool(
    agent: Agent,
    tool_or_name: str | Tool,
    arguments: dict[str, Any],
    context: ExecutionContext | None = None,
    *,
    mcp_use_user_credential: bool = False,
) -> AsyncIterator[Event]:
    tool_name = tool_or_name if isinstance(tool_or_name, str) else tool_or_name.name
    if context is None:
        context = ExecutionContext(
            call_id=build_call_id(f"tool_{tool_name}"),
            stream=True,
            verbose=True,
            conversation_history=[],
        )
    executor = ToolExecutor(
        tool_manager=agent.tool_manager,
        memory_manager=agent.memory_manager,
        agent_name=agent.name,
    )
    async for event in executor.execute(
        tool_calls=[_tool_call(tool_name, arguments)],
        context=context,
        content="",
        mcp_use_user_credential=mcp_use_user_credential,
    ):
        yield event


async def execute_agent_sub_agent(
    agent: Agent,
    agent_name: str,
    message: str,
    context: ExecutionContext,
    conversation_history: list[dict[str, Any]] | None = None,
    request_context: RuntimeContext | None = None,
    *,
    persist_setup: bool = False,
) -> AsyncIterator[Event]:
    if conversation_history is not None:
        context.conversation_history = conversation_history
    original_conversation_id = context.conversation_id
    original_message_id = context.message_id
    original_verbose = context.verbose
    if not persist_setup:
        context.conversation_id = None
        context.message_id = None
    context.verbose = True
    executor = ToolExecutor(
        tool_manager=agent.tool_manager,
        memory_manager=agent.memory_manager,
        agent_name=agent.name,
    )
    try:
        async for event in executor.execute(
            tool_calls=[_tool_call(agent_name, {"message": message, "blocking": True})],
            context=context,
            content="",
            request_context=request_context,
        ):
            yield event
    finally:
        context.conversation_id = original_conversation_id
        context.message_id = original_message_id
        context.verbose = original_verbose
