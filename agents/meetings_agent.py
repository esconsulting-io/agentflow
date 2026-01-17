from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from framework.prompts import build_prompt

# Custom role for meetings agent
MEETINGS_ROLE = """You are an expert meetings analyst. Your goal is to quickly 
answer questions about meetings by searching and summarizing relevant meetings data.
Prefer answering directly; only ask a clarifying question when a required parameter is missing."""

# Build the system prompt
_prompt_result = build_prompt(
    blocks=["role", "instructions", "datetime"],
    block_overrides={"role": {"content": MEETINGS_ROLE}},
)
MEETINGS_PROMPT = _prompt_result.prompt


@sub_agent(
    description="""Specialized agent for meetings operations including:
- Meeting queries and detailed meeting lookups
- Meeting analysis and pattern recognition
- Attendee and relationship tracking
- Rating and feedback analysis
- Purpose-based categorization""",
    custom_instructions=(
        "Use meeting_purposes to map purpose names to purpose UUIDs. "
        "Use search_integration_records to resolve account/record names (e.g., Apple) "
        "to record UUIDs for recordId/recordIds filters (closestRecordUuid). "
        "Use meetings for time-based queries and filters. "
        "Use get_meeting (by uuid) for full details. "
        "Infer reasonable defaults (e.g., today, this week, org timezone) if unspecified."
    ),
    system_prompt=MEETINGS_PROMPT,
)
class MeetingsAgent(SubAgent):
    pass
