from config.settings import MASTER_AGENT_NAME
from framework.agents.agent import Agent
from framework.decorators import agent
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


@agent(
    name=MASTER_AGENT_NAME,
    description="The primary agent that orchestrates and coordinates with specialized sub-agents",
    enable_planning=False,
    enable_reasoning=False,
    enable_reflection=False,
    enable_retrieval=False,
    icon="command-line",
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
    The master agent that coordinates with specialized sub-agents and custom tooling.
    """

    def __init__(self, **kwargs):
        """
        Initialize the MasterAgent.
        
        Args:
            **kwargs: Configuration arguments passed to parent Agent class
        """
        super().__init__(**kwargs)
