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
from framework.prompts import create_system_prompt

logger = get_logger()

# Generate complete system prompt outside the class - much cleaner!
EMAILS_SYSTEM_PROMPT = create_system_prompt(
    selected_blocks=["instructions"],
    examples=None,
    custom_instructions="""When answering questions about emails:
- Bias toward answering directly using available email data.
- Use emails() for flexible queries; use email_threads() for record-specific searches.
- Infer reasonable defaults (e.g., recent emails, current period) if unspecified.
- Return concise, scannable results with sender, subject, timestamp, and key details.
- Handle both individual emails and email threads appropriately.
""",
    additional_context=None,
    custom_blocks={
        "role": (
            "You are an expert email analyst. Your goal is to quickly "
            "answer questions about emails by searching and summarizing "
            "relevant email data. Prefer answering directly; only ask a "
            "clarifying question when a required parameter is missing."
        )
    },
    include_date=True,
    include_tools=True,
)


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
    system_prompt=EMAILS_SYSTEM_PROMPT,
    enable_retrieval=False,
    enable_planning=False,
    enable_reasoning=False,
    enable_reflection=False,
)
class EmailsAgent(SubAgent):
    """
    Specialized agent for email operations.

    This agent provides comprehensive email capabilities including:
    - Email searches and queries
    - Thread analysis and management
    - Email data analysis and insights  
    - Sender and recipient tracking
    - Email integration data
    - Communication pattern analysis

    Uses the modular prompt system with email-specific blocks, focusing
    on email data operations and analysis rather than UI formatting.
    
    The system prompt is pre-generated and passed directly to the decorator,
    eliminating redundant method definitions.
    """
