from framework import BaseAgent
from framework.tools.decorators import agent
from core.config import MASTER_AGENT_NAME
from framework.streaming.enhanced_logger import get_logger

logger = get_logger()

@agent(
    name=MASTER_AGENT_NAME,
    description="The primary orchestrating agent capable of executing complex tasks.",
    enable_planning=False,    # Disabled for basic testing
    enable_reasoning=True,   # Disabled for basic testing
    enable_reflection=False,  # Disabled for basic testing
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
class MasterAgent(BaseAgent):
    pass
