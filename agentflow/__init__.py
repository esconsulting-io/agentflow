"""
AgentFlow SDK

A Python SDK for programmatically creating and managing agents, tools, and knowledge bases.

Usage:
    import agentflow as af

    # Initialize the client (sets global endpoint)
    af.Client(endpoint="http://localhost:8000")

    # Quick chat with default agent (MainAgent)
    response = await af.chat("Hello!")

    # Or use environment variable:
    # export AGENTFLOW_ENDPOINT=http://localhost:8000

    # Get an existing agent
    agent = await af.Agent.get("MeetingsAgent")

    # Create a new sub-agent under MainAgent (the server only exposes
    # sub-agent creation; there is no top-level POST /agents endpoint)
    main = await af.Agent.get("MainAgent")
    agent = await af.Agent.create(
        name="MyAgent",
        parent_agent_id=main.id,
        description="A helpful assistant",
        system_prompt="You are a helpful assistant...",
    )

    # Register a tool from a function
    async def calculate(x: int, y: int) -> int:
        '''Add two numbers.'''
        return x + y

    await agent.register_tool(calculate)

    # Work with knowledge bases
    kb = await af.KnowledgeBase.get("Company Docs")
    results = await kb.search("How do I submit expenses?")

    # Register knowledge base with agent
    await agent.register_knowledge_base(kb)

    # List all knowledge bases
    all_kbs = await af.KnowledgeBase.list()

    # Get typed responses
    from pydantic import BaseModel

    class Analysis(BaseModel):
        sentiment: str
        confidence: float

    result = await agent.chat("Analyze: Great product!", response_model=Analysis)
    print(result.sentiment)  # Typed!
"""

from agentflow.agent import Agent, AgentConfig, SubAgent
from agentflow.approval import Approval, ApprovalInfo
from agentflow.artifact import Artifact, ArtifactInfo
from agentflow.batch import Batch, BatchStatus
from agentflow.client import Client
from agentflow.conversation import Conversation, ConversationInfo, Message
from agentflow.knowledge_base import KB, KBConfig, KnowledgeBase, SearchResult
from agentflow.memory import Memory, MemoryBlock
from agentflow.settings import Settings
from agentflow.skill import Skill, SkillInfo
from agentflow.system import HealthStatus, System, SystemInfo
from agentflow.tool import Tool, ToolConfig

__all__ = [
    # Client
    "Client",
    # Core classes
    "Agent",
    "AgentConfig",
    "SubAgent",
    "Tool",
    "ToolConfig",
    # Knowledge Bases
    "KnowledgeBase",
    "KBConfig",
    "SearchResult",
    "KB",
    # Skills
    "Skill",
    "SkillInfo",
    # System
    "System",
    "HealthStatus",
    "SystemInfo",
    # Conversations
    "Conversation",
    "ConversationInfo",
    "Message",
    # Artifacts
    "Artifact",
    "ArtifactInfo",
    # Approvals
    "Approval",
    "ApprovalInfo",
    # Batch
    "Batch",
    "BatchStatus",
    # Settings
    "Settings",
    # Memory
    "Memory",
    "MemoryBlock",
    # Convenience functions
    "chat",
    "run",
]

__version__ = "0.1.0"


# Default agent name for quick access
_DEFAULT_AGENT = "MainAgent"


async def chat(
    message: str,
    agent: str | Agent | None = None,
    conversation_id: str | None = None,
    stream: bool = False,
    response_model: type | None = None,
    **kwargs,
):
    """
    Quick chat with an agent.

    Uses the default agent (MainAgent) if no agent specified.

    Args:
        message: User message
        agent: Agent name, ID, or Agent instance (default: MainAgent)
        conversation_id: Optional conversation ID for context
        stream: Whether to stream the response
        response_model: Optional Pydantic model for structured output
        **kwargs: Additional parameters

    Returns:
        Agent response (string, typed model, or async generator)

    Example:
        import agentflow as af

        af.Client(endpoint="http://localhost:8000")

        # Quick chat with default agent
        response = await af.chat("What's the weather like?")

        # Chat with specific agent
        response = await af.chat("Hello", agent="MeetingsAgent")

        # Get typed response
        from pydantic import BaseModel

        class Weather(BaseModel):
            temperature: int
            conditions: str

        weather = await af.chat(
            "What's the weather in NYC?",
            response_model=Weather
        )
    """
    # Resolve agent
    if agent is None:
        agent_instance = await Agent.get(_DEFAULT_AGENT)
    elif isinstance(agent, str):
        agent_instance = await Agent.get(agent)
    else:
        agent_instance = agent

    return await agent_instance.chat(
        message,
        conversation_id=conversation_id,
        stream=stream,
        response_model=response_model,
        **kwargs,
    )


async def run(
    message: str,
    agent: str | Agent | None = None,
    conversation_id: str | None = None,
    stream: bool = False,
    response_model: type | None = None,
    **kwargs,
):
    """
    Alias for chat(). Run a message through an agent.

    See chat() for full documentation.
    """
    return await chat(
        message,
        agent=agent,
        conversation_id=conversation_id,
        stream=stream,
        response_model=response_model,
        **kwargs,
    )
