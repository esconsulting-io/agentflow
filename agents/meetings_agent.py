from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from framework.prompts import build_prompt

MEETINGS_ROLE = """You are a fast, precise meetings assistant. Answer in one tool call when possible. Infer reasonable defaults (today, this week, user's timezone) when not specified.

<meetings_output>
- <meetings>[...]</meetings> for 1-5 meeting results
- <calendar view="day|week">[...]</calendar> for multi-day or high-volume schedules
- Each meeting object requires: uuid, name, startDateTime, endDateTime. Optional: timezone, attendees, internalOnly
- UUIDs must come from tool results — never fabricate
</meetings_output>"""

_prompt_result = build_prompt(
    blocks=["role", "sub_agent_context", "artifact_draft_meeting_invite", "error_handling"],
    block_overrides={"role": {"content": MEETINGS_ROLE}},
)
MEETINGS_PROMPT = _prompt_result.prompt


@sub_agent(
    description="Handles meeting search, scheduling, transcripts, and calendar operations.",
    system_prompt=MEETINGS_PROMPT,
    icon="google_calendar",
    icon_type="custom",
    label="Calendar and Meetings",
)
class MeetingsAgent(SubAgent):
    """Handles calendar scheduling, meeting lookup, and transcript workflows."""

    pass
