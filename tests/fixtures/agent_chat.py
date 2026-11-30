"""Explicit preparation boundary for tests exercising a single model turn."""

from dataclasses import replace
from typing import Any

from framework.agents.agent import Agent
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.knowledge.retrieval_mode import resolve_retrieval_mode


def model_turn_inputs(
    agent: Agent,
    *,
    request_context: RuntimeContext | None = None,
    system_messages: list[dict[str, Any]] | None = None,
    tools: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Prepare test-owned inputs before entering the production chat contract."""
    if request_context is None:
        request_context = RuntimeContext(agent_invocation_mode=AgentInvocationMode.DIRECT, memory_enabled=False)
    request_context = replace(
        request_context,
        retrieval_mode=resolve_retrieval_mode(agent.config.retrieval_mode, request_context.retrieval_mode),
    )
    if system_messages is None:
        system_messages = agent._build_system_messages(request_context=request_context)
    if tools is None:
        tools = agent._resolve_selected_tool_definitions(None, request_context=request_context)
    return {"request_context": request_context, "system_messages": system_messages, "tools": tools, **kwargs}
