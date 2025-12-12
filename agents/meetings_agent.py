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
- Calendar searches and meeting queries
- Meeting analysis and pattern recognition
- Attendee and relationship tracking
- Rating and feedback analysis
- Purpose-based categorization""",
    system_prompt=MEETINGS_PROMPT,
)
class MeetingsAgent(SubAgent):
    pass
