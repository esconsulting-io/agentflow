"""Public agent authoring contracts."""

from agentflow_core.agent_catalog.shared_registry import get_agent_registry
from agentflow_core.agents.agent import Agent
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.agents.turn_steps import (
    ChatTurnResult,
    FinalTranscriptRequest,
    LLMCallOverrides,
    ModelTurnRequest,
    ModelTurnStream,
    RuntimeContextInvariants,
    ToolCallsRequest,
    TurnSteps,
)
from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.decorators import agent, sub_agent
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.models.events import EventType, get_end_event_result
from agentflow_core.models.executable import reserve_owned_seq_block


async def get_agent(name: str) -> Agent | None:
    """Look up a configured agent in the initialized installation registry."""
    return await get_agent_registry().get_agent_by_name(name)


__all__ = [
    "reserve_owned_seq_block",
    "get_end_event_result",
    "get_agent",
    "MAIN_AGENT_NAME",
    "Agent",
    "AgentFactory",
    "AgentInvocationMode",
    "EventType",
    "RuntimeContext",
    "SubAgent",
    "TurnSteps",
    "ModelTurnRequest",
    "ModelTurnStream",
    "ToolCallsRequest",
    "FinalTranscriptRequest",
    "ChatTurnResult",
    "LLMCallOverrides",
    "RuntimeContextInvariants",
    "agent",
    "sub_agent",
]
