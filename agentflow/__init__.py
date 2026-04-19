"""
AgentFlow SDK — Python client for creating and managing agents, tools, and knowledge bases.

Quick start:

    import agentflow as af

    af.Client(endpoint="http://localhost:8000")  # or set AGENTFLOW_ENDPOINT
    agent = await af.Agent.get("MainAgent")
    response = await agent.chat("Hello!")

See ``examples/`` for end-to-end recipes (tool registration, KB search,
typed responses, sub-agent creation, etc.).
"""

from agentflow.agent import Agent, AgentConfig, SubAgent
from agentflow.approval import Approval
from agentflow.artifact import Artifact
from agentflow.artifact_type import ArtifactType
from agentflow.batch import Batch, BatchStatus
from agentflow.client import Client
from agentflow.conversation import Conversation, Message
from agentflow.knowledge_base import KnowledgeBase, SearchResult
from agentflow.memory import Memory, MemoryBlock
from agentflow.settings import Settings
from agentflow.skill import Skill
from agentflow.system import HealthStatus, System
from agentflow.tool import Tool

__all__ = [
    # Client
    "Client",
    # Core classes
    "Agent",
    "AgentConfig",
    "SubAgent",
    "Tool",
    # Knowledge Bases
    "KnowledgeBase",
    "SearchResult",
    # Skills
    "Skill",
    # System
    "System",
    "HealthStatus",
    # Conversations
    "Conversation",
    "Message",
    # Artifacts
    "Artifact",
    "ArtifactType",
    # Approvals
    "Approval",
    # Batch
    "Batch",
    "BatchStatus",
    # Settings
    "Settings",
    # Memory
    "Memory",
    "MemoryBlock",
]

__version__ = "0.1.0"
