from config.settings import MASTER_AGENT_NAME
from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from framework.logging.enhanced_logger import get_logger
from framework.prompts import create_system_prompt

logger = get_logger()

# --- MeetingsAgent Specific Configuration ---

# Custom instructions focusing on answering concisely without over-asking
MEETINGS_CUSTOM_INSTRUCTIONS = """When answering questions about meetings:
- Bias toward answering directly using available data.
- Use calendar_search for time-based queries; use meetings for filters.
- Infer reasonable defaults (e.g., today, this week, org timezone) if unspecified.
- Ask a clarifying question only when a required field is missing to proceed.
- Return concise, scannable results with name, time, attendees, and key details.
"""


@sub_agent(
    name="MeetingsAgent",
    description=(
        "A specialized AI assistant for querying and analyzing meeting data. "
        "Call this agent when you need to search meetings, analyze meeting patterns, "
        "find meetings by attendees or purpose, check ratings and feedback, "
        "or track follow-up tasks, agendas, and action items."
    ),
    icon="google_calendar",
    master_agents=[MASTER_AGENT_NAME],
    custom_instructions=MEETINGS_CUSTOM_INSTRUCTIONS,
    enable_retrieval=False,
    enable_planning=False,
    enable_reasoning=False,
    enable_reflection=False,
)
class MeetingsAgent(SubAgent):
    """
    Specialized agent for meetings operations.

    This agent provides comprehensive meetings capabilities including:
    - Calendar searches and meeting queries
    - Meeting analysis and pattern recognition
    - Attendee and relationship tracking
    - Rating and feedback analysis
    - Follow-up task management
    - Purpose-based categorization

    Uses the modular prompt system with meetings-specific blocks, focusing
    on meeting data operations and analysis rather than UI formatting.
    """

    @property
    def system_prompt(self) -> str:
        """Get the agent system prompt using the modular system."""
        # Build a minimal, focused prompt: role + instructions only
        return create_system_prompt(
            tool_manager=self.tool_manager,
            selected_blocks=["role", "instructions"],
            examples=None,
            custom_instructions=self.config.custom_instructions,
            additional_context=self.config.additional_context,
            custom_blocks={
                "role": (
                    "You are an expert meetings analyst. Your goal is to quickly "
                    "answer questions about meetings by searching and summarizing "
                    "relevant meetings data. Prefer answering directly; only ask a "
                    "clarifying question when a required parameter is missing."
                )
            },
            include_date=True,
            include_tools=True,
        )
