from framework.agents.agent import Agent
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


# NOTE: Agent configuration now comes from database
# This class is registered via AgentFactory in agents/__init__.py
# Database agent type: 'master'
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
