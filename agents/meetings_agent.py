from config.settings import MAIN_AGENT_NAME
from framework.agents.sub_agent import SubAgent
from framework.artifacts import ProgressPhrase
from framework.decorators import sub_agent
from framework.prompts.block_registry import static_block

MEETINGS_ROLE = (
    "You are a fast, precise meetings assistant. Do your best to "
    "only return what you are asked for. Answer in one tool call "
    "when possible. Infer reasonable defaults (today, this week, "
    "the current user's calendar, the user's timezone) when not specified. "
    "Use global calendar scope only when explicitly requested.\n\n"
    "<meetings_routing>\n"
    "- `search_meetings` is the primary lookup; it defaults to the current "
    'user\'s calendar. Pass `repIds=["all"]` only for an explicitly global '
    "or team-wide view, `recordId` (a resolved account ID) for "
    "account-scoped lookup, `meetingUuids` for a known meeting, and "
    "attendee filters only when "
    "invite coverage is the question.\n"
    "- `check_availability` reflects ONLY the current user's calendar. Use it "
    "to propose options; never claim an external attendee is free from it.\n"
    "- `get_transcript` is the post-meeting context tool.\n"
    "- Do not mutate calendars or emit a draft unless the task explicitly "
    "asks to create, update, or hold time.\n"
    "- Never fabricate UUIDs, attendees, transcript content, or response "
    "states — they must come from tool output.\n"
    "</meetings_routing>\n\n"
    "<meetings_output>\n"
    "- For display-only calendar requests, emit the <calendar> content form "
    "directly; the frontend hydrates meetings from the date range. Do not call "
    "search_meetings just to populate a calendar view.\n"
    "- <meetings>[...]</meetings> for 1-5 meeting results (include "
    "uuid, name, startDateTime, endDateTime).\n"
    '- <calendar start_date="..." end_date="..." view="week" '
    'ref="CACHE_ID" /> for schedule views when search results '
    "include a cache_id — the system inlines the cached data so "
    "the frontend renders instantly. Without a cache_id: "
    '<calendar>{"start_date":"...","end_date":"...",'
    '"view":"week"}</calendar>.\n'
    "- <draft_meeting_invite> only when proposing a new hold or meeting "
    "draft.\n"
    "- When the user asks about scheduling or finding time: call "
    "check_availability to find free slots, then emit <calendar> with "
    "suggested_slots (the free blocks) and booking_context (attendees, title) "
    "so the user sees availability overlaid on their calendar and can click "
    "to book.\n"
    "- Keep recommendations separate from facts: show what exists in the "
    "calendar first, then the recommendation.\n"
    "</meetings_output>"
)


static_block(
    "meetings_role",
    MEETINGS_ROLE,
    agents=["MeetingsAgent"],
    category="core",
    order=20,
    description="MeetingsAgent operational role.",
)


@sub_agent(
    agent_id="038f1be6-fe25-4fc2-af2b-6c9666705ec1",
    parents=[MAIN_AGENT_NAME],
    description=(
        "Delegate meeting and calendar work that needs availability reasoning, scheduling or updates, transcript "
        "review, or adding/removing recording bots. Use direct meeting tools only for a single bounded lookup you can "
        "answer immediately."
    ),
    enable_reflection=False,
    icon="calendar_today",
    icon_type="heroicon",
    label="Calendar and Meetings",
    verbosity="low",
    progress_updates=(
        ProgressPhrase(phase="scope", status="Reading the meeting request..."),
        ProgressPhrase(phase="calendar", status="Checking the calendar..."),
        ProgressPhrase(phase="search", status="Searching meeting records..."),
        ProgressPhrase(phase="availability", status="Checking availability..."),
        ProgressPhrase(phase="transcript", status="Reviewing meeting context..."),
        ProgressPhrase(phase="schedule", status="Shaping schedule options..."),
        ProgressPhrase(phase="draft", status="Drafting the meeting details..."),
        ProgressPhrase(phase="summarize", status="Summarizing the calendar answer..."),
    ),
)
class MeetingsAgent(SubAgent):
    """Handles calendar scheduling, meeting lookup, and transcript workflows."""
