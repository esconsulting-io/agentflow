"""Public agent authoring contracts."""

from config.agent_identity import MAIN_AGENT_NAME
from framework.agent_catalog.shared_registry import get_agent_registry
from framework.agents.agent import Agent
from framework.agents.agent_factory import AgentFactory
from framework.agents.sub_agent import SubAgent
from framework.agents.turn_steps import (
    ChatTurnResult,
    FinalTranscriptRequest,
    LLMCallOverrides,
    ModelTurnRequest,
    ModelTurnStream,
    RuntimeContextInvariants,
    ToolCallsRequest,
    TurnSteps,
)
from framework.decorators import agent, sub_agent
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.models.events import EventType, get_end_event_result
from framework.models.executable import reserve_owned_seq_block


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
