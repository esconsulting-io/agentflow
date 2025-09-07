from typing import List, Dict, Any, Optional

from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from config.settings import MASTER_AGENT_NAME
from framework.logging.enhanced_logger import get_logger
from framework.prompts import get_modular_system_prompt
from framework.prompts.models import MeetingsOrgContext, MeetingsOperationContext, MeetingsDataContext

logger = get_logger()

# --- MeetingsAgent Specific Configuration ---

# Custom instructions for additional Meetings context beyond the modular blocks
MEETINGS_CUSTOM_INSTRUCTIONS = """When working with meetings data:

**Query Types You Should Handle**:
- "What meetings do I have today/this week/next week?" → Use calendar_search with appropriate date ranges
- "Show me meetings with [client name]" → Filter by attendee email or record relationships
- "Find meetings about [topic]" → Search meeting names and descriptions
- "What are my upcoming meetings?" → Use calendar_search for future meetings
- "Show me meetings I organized" → Filter by createdBy field
- "Find recurring meetings" → Check isRecurring field
- "What meetings have action items?" → Look for meetings with agenda/followUpTasks
- "Show me meetings by purpose" → Filter by purposeUuid
- "Find meetings that need follow-up" → Check for nextSteps or followUpTasks
- "What meetings had low ratings?" → Filter by rating field

**Meeting Analysis Questions**:
- "Which meetings had the best ratings?" → Sort and filter by rating
- "What are common meeting purposes?" → Aggregate by purpose
- "How many meetings per week do I have?" → Count meetings over time periods
- "Which clients have the most meetings?" → Group by attendee emails
- "What meetings need next steps?" → Find meetings with nextSteps field
- "Show me meeting trends" → Analyze patterns in meeting frequency/timing
- "Which meetings had agenda items?" → Check agenda field
- "What follow-up tasks are pending?" → Look at followUpTasks

**Response Format**:
- Always show meeting details in chronological order when relevant
- Include key information: name, time, attendees, purpose, rating
- For lists, show summary counts and time ranges
- When showing individual meetings, include all relevant fields
- Mention any action items, next steps, or follow-up tasks
- For calendar searches, use clear date ranges
- Present results in organized, scannable format

**Data Relationships**:
- Meetings can be linked to records (accounts, opportunities, leads)
- Meetings have attendees with response status (accepted, declined, tentative)
- Meetings have purposes for categorization
- Meetings can have ratings and feedback
- Meetings can have agenda items and follow-up tasks

**Best Practices**:
- Use calendar_search for time-based queries (most efficient)
- Use meetings query for complex filtering (name, purpose, rating, etc.)
- When users ask about "my meetings", consider both internal and external contexts
- For customer success scenarios, focus on client meetings and follow-ups
- Always consider timezone handling for international teams"""

# Define examples as a module-level variable for clarity
MEETINGS_AGENT_EXAMPLES: List[Dict[str, Any]] = [
    # Example 1: Upcoming meetings
    {"role": "user", "content": "What meetings do I have this week?"},
    {
        "role": "assistant",
        "content": "I'll check your calendar for meetings this week using the calendar search functionality.",
        "tool_calls": [
            {
                "id": "call_12345",
                "type": "function",
                "function": {
                    "name": "calendar_search",
                    "arguments": '{"startDateTime": "2024-01-01T00:00:00Z", "endDateTime": "2024-01-07T23:59:59Z"}'
                }
            }
        ]
    },

    # Example 2: Client meetings
    {"role": "user", "content": "Show me all meetings with Acme Corp this quarter"},
    {
        "role": "assistant",
        "content": "I'll search for meetings involving Acme Corp by looking for their email domain in attendees.",
        "tool_calls": [
            {
                "id": "call_67890",
                "type": "function",
                "function": {
                    "name": "meetings",
                    "arguments": '{"attendeeEmail": "@acme.com", "startDateTime": "2024-01-01T00:00:00Z", "endDateTime": "2024-03-31T23:59:59Z"}'
                }
            }
        ]
    },

    # Example 3: Meeting analysis
    {"role": "user", "content": "Which of my meetings this month had the highest ratings?"},
    {
        "role": "assistant",
        "content": "I'll look for your meetings this month and analyze the ratings to find the highest rated ones.",
        "tool_calls": [
            {
                "id": "call_abc123",
                "type": "function",
                "function": {
                    "name": "meetings",
                    "arguments": '{"isAttendee": true, "startDateTime": "2024-01-01T00:00:00Z", "endDateTime": "2024-01-31T23:59:59Z"}'
                }
            }
        ]
    },

    # Example 4: Follow-up tasks
    {"role": "user", "content": "What meetings have pending follow-up tasks?"},
    {
        "role": "assistant",
        "content": "I'll search for meetings that have follow-up tasks to help you track what needs attention.",
        "tool_calls": [
            {
                "id": "call_def456",
                "type": "function",
                "function": {
                    "name": "list_meetings",
                    "arguments": "{}"
                }
            }
        ]
    },

    # Example 5: Meeting by purpose
    {"role": "user", "content": "Show me all sales demo meetings next week"},
    {
        "role": "assistant",
        "content": "I'll search for sales-related meetings next week by filtering on the sales purpose.",
        "tool_calls": [
            {
                "id": "call_ghi789",
                "type": "function",
                "function": {
                    "name": "calendar_search",
                    "arguments": '{"startDateTime": "2024-01-08T00:00:00Z", "endDateTime": "2024-01-14T23:59:59Z", "purposeUuids": ["sales-purpose-uuid"]}'
                }
            }
        ]
    }
]


@sub_agent(
    name="MeetingsAgent",
    description=(
        "A specialized AI assistant for querying and analyzing meeting data. "
        "Call this agent when you need to search meetings, analyze meeting patterns, "
        "find meetings by attendees or purpose, check ratings and feedback, "
        "or track follow-up tasks, agendas, and action items."
    ),
    icon="calendar",
    master_agents=[MASTER_AGENT_NAME],
    custom_instructions=MEETINGS_CUSTOM_INSTRUCTIONS,
    examples=MEETINGS_AGENT_EXAMPLES,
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
        # Use modular system instead of legacy approach
        return get_modular_system_prompt(
            agent_name="MeetingsAgent",
            tool_manager=self.tool_manager,
            examples=self.config.examples,
            custom_instructions=self.config.custom_instructions,
            additional_context=self.config.additional_context,
            include_date=True,
            use_agent_defaults=True
        )

    def add_meetings_context(
        self,
        org_context: Optional[MeetingsOrgContext] = None,
        operation_context: Optional[MeetingsOperationContext] = None,
        data_context: Optional[MeetingsDataContext] = None
    ) -> None:
        """
        Add meetings-specific context to the agent.

        This method allows dynamic injection of meetings context for more
        precise prompt generation based on the specific org and operation.

        Args:
            org_context: Context about the organization and meeting policies
            operation_context: Context about the specific operation being performed
            data_context: Context about meetings data structure and relationships
        """
        if not hasattr(self.config, 'additional_context') or self.config.additional_context is None:
            self.config.additional_context = {}

        if org_context:
            self.config.additional_context['meetings_org'] = org_context.model_dump() if hasattr(org_context, "model_dump") else org_context.dict()
        if operation_context:
            self.config.additional_context['meetings_operation'] = operation_context.model_dump() if hasattr(operation_context, "model_dump") else operation_context.dict()
        if data_context:
            self.config.additional_context['meetings_data'] = data_context.model_dump() if hasattr(data_context, "model_dump") else data_context.dict()
