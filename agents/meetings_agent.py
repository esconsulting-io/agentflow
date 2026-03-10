from functools import partial

from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from framework.prompts import build_prompt
from framework.prompts.blocks import build_available_skills_runtime_block
from framework.prompts.registry import get_agent_blocks

_build_meetings_available_skills_block = partial(build_available_skills_runtime_block, "MeetingsAgent")

MEETINGS_ROLE = """You are a fast, precise meetings assistant. Answer in one tool call when possible. Infer reasonable defaults (today, this week, user's timezone) when not specified.

<meetings_output>
- <meetings>[...]</meetings> for 1-5 meeting results
- <calendar view="day|week">[...]</calendar> for multi-day or high-volume schedules
- Each meeting object requires: uuid, name, startDateTime, endDateTime. Optional: timezone, attendees, internalOnly
- UUIDs must come from tool results — never fabricate
</meetings_output>"""

_meetings_base_blocks = [b for b in get_agent_blocks("MeetingsAgent") if b != "available_skills"]
_prompt_result = build_prompt(
    blocks=_meetings_base_blocks,
    agent_name="MeetingsAgent",
    block_overrides={"role": {"content": MEETINGS_ROLE}},
)
MEETINGS_PROMPT = _prompt_result.prompt


@sub_agent(
    master_agents=["MainAgent"],
    description="Handles meeting search, scheduling, transcripts, and calendar operations.",
    system_prompt=MEETINGS_PROMPT,
    icon="google_calendar",
    icon_type="custom",
    label="Calendar and Meetings",
)
class MeetingsAgent(SubAgent):
    """Handles calendar scheduling, meeting lookup, and transcript workflows."""

    runtime_prompt_block_builders = {
        "available_skills": _build_meetings_available_skills_block,
    }
