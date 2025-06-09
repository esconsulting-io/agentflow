from framework import BaseAgent
from framework.decorators import agent
from core.config import MASTER_AGENT_NAME
from framework.enhanced_logger import get_logger

logger = get_logger()

@agent(
    name=MASTER_AGENT_NAME,
    description="The primary orchestrating agent capable of executing complex tasks.",
    enable_planning=True,
    enable_thinking=True,
    enable_self_reflection=True,
    knowledge_bases=[
        {
            "name": "playbook",
            "source_type": "file",
            "source_paths": ["knowledge_docs/mock_playbook.txt"],
            "vector_db_type": "faiss",
            "search_type": "hybrid",
            "similarity_threshold": 0.10,
            "auto_search": True
        }
    ]
)
class MasterAgent(BaseAgent):
    pass
