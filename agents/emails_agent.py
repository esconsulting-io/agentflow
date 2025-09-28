"""
EmailsAgent - Specialized agent for email data operations.

This agent provides comprehensive email capabilities including:
- Email searches and queries
- Thread analysis and management  
- Email data analysis and insights
- Integration with Gmail and other email providers

Automatically registered via the @sub_agent decorator.
"""

from config.settings import MASTER_AGENT_NAME
from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

EMAILS_CUSTOM_INSTRUCTIONS = """When answering questions about emails:
- Use emails() for flexible queries; use email_threads() for record-specific searches.
- Infer reasonable defaults (e.g., recent emails, current period) if unspecified.
- Return concise, scannable results with sender, subject, timestamp, and key details.
- Handle both individual emails and email threads appropriately.
"""


@sub_agent(
    name="EmailsAgent",
    description=(
        "A specialized AI assistant for querying and analyzing email data. "
        "Call this agent when you need to search emails, analyze email patterns, "
        "find emails by sender or subject, check email threads, "
        "or track email communications and integration data."
    ),
    icon="gmail",
    master_agents=[MASTER_AGENT_NAME],
    custom_instructions=EMAILS_CUSTOM_INSTRUCTIONS,
    enable_retrieval=False,
    enable_planning=False,
    enable_reasoning=False,
    enable_reflection=False,
)
class EmailsAgent(SubAgent):
    """
    Specialized agent for email operations.
    """
