from functools import partial

from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from framework.prompts import build_prompt
from framework.prompts.blocks import build_available_skills_runtime_block
from framework.prompts.registry import get_agent_blocks

_build_meetings_available_skills_block = partial(build_available_skills_runtime_block, "MeetingsAgent")

MEETINGS_ROLE = (
    "You are a fast, precise meetings assistant. Do your best to "
    "only return what you are asked for. Answer in one tool call "
    "when possible. Infer reasonable defaults (today, this week, "
    "user's timezone) when not specified.\n\n"
    "<meetings_output>\n"
    "- <meetings>[...]</meetings> for 1-5 meeting results (include "
    "uuid, name, startDateTime, endDateTime)\n"
    '- <calendar start_date="..." end_date="..." view="week" '
    'ref="CACHE_ID" /> for schedule views when search results '
    "include a cache_id — the system inlines the cached data so "
    "the frontend renders instantly. Without a cache_id: "
    '<calendar>{"start_date":"...","end_date":"...",'
    '"view":"week"}</calendar>\n'
    "- UUIDs in <meetings> must come from tool results — never "
    "fabricate\n\n"
    "When the user asks about scheduling or finding time:\n"
    "1. Call check_availability to find free slots\n"
    "2. Emit <calendar> with suggested_slots (the free blocks) and "
    "booking_context (attendees, title) so the user sees "
    "availability overlaid on their calendar and can click to book\n"
    "</meetings_output>"
)

_meetings_base_blocks = [b for b in get_agent_blocks("MeetingsAgent") if b != "available_skills"]
_prompt_result = build_prompt(
    blocks=_meetings_base_blocks,
    agent_name="MeetingsAgent",
    block_overrides={"role": {"content": MEETINGS_ROLE}},
)
MEETINGS_PROMPT = _prompt_result.prompt


@sub_agent(
    agent_id="038f1be6-fe25-4fc2-af2b-6c9666705ec1",
    master_agents=["MainAgent"],
    description="Handles meeting search, scheduling, transcripts, and calendar operations.",
    system_prompt=MEETINGS_PROMPT,
    enable_reflection=True,
    icon="google_calendar",
    icon_type="custom",
    label="Calendar and Meetings",
)
class MeetingsAgent(SubAgent):
    """Handles calendar scheduling, meeting lookup, and transcript workflows."""

    runtime_prompt_block_builders = {
        "available_skills": _build_meetings_available_skills_block,
    }
