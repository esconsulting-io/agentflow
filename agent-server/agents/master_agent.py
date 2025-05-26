from framework import BaseAgent
from framework.decorators import agent
from core.config import MASTER_AGENT_NAME
from framework.enhanced_logger import get_logger

logger = get_logger()

@agent(
    name=MASTER_AGENT_NAME,
    description="The primary orchestrating agent capable of planning complex tasks.",
    enable_reasoning=False
)
class MasterAgent(BaseAgent):
    pass

# This file only defines the MasterAgent class.
# Instantiation will happen in startup.py.
