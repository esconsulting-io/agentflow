"""
EmailsAgent - Specialized agent for email data operations.

This agent provides comprehensive email capabilities including:
- Email searches and queries
- Thread analysis and management  
- Email data analysis and insights
- Integration with Gmail and other email providers

Registered via AgentFactory in agents/__init__.py.
Database configuration in migration 003_new_agent_architecture.
"""

from framework.agents.sub_agent import SubAgent
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# NOTE: Agent configuration now comes from database
# This class is registered via AgentFactory in agents/__init__.py
# Database agent type: 'emails'
class EmailsAgent(SubAgent):
    """
    Specialized agent for email operations.
    """

    def __init__(self, **kwargs):
        """
        Initialize the EmailsAgent.

        Args:
            **kwargs: Configuration arguments passed to parent SubAgent class
        """
        super().__init__(**kwargs)
