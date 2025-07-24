from typing import AsyncIterator
from framework.decorators import agent
from framework.agents.agent import Agent
from config.settings import MASTER_AGENT_NAME
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

@agent(
    name="MasterAgent",
    description="The primary agent that orchestrates and coordinates with specialized sub-agents",
    enable_planning=False,
    enable_reasoning=False,
    enable_reflection=False,
    icon="sparkles",
    # knowledge_bases=[
    #     {
    #         "name": "playbook",
    #         "source_type": "file",
    #         "source_paths": ["knowledge_docs/mock_playbook.txt"],
    #         "vector_db_type": "faiss",
    #         "search_type": "hybrid",
    #         "similarity_threshold": 0.10
    #     }
    # ]
)
class MasterAgent(Agent):
    """
    The master agent that coordinates with specialized sub-agents.
    
    This agent can delegate tasks to specialized agents like SalesforceAgent
    based on the nature of the request.
    
    The MasterAgent uses the base Agent functionality without additional
    custom logic, relying on the framework's tool discovery and sub-agent
    delegation capabilities.
    """
    
    async def _do(self, input: str, context) -> AsyncIterator:
        """
        Execute agent logic using the standard Agent implementation.
        
        The MasterAgent leverages the base Agent class functionality
        for tool execution and LLM interaction.
        """
        # Use the parent Agent's implementation
        async for event in super()._do(input, context):
            yield event
