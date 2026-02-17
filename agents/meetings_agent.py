from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from framework.prompts import build_prompt

# Custom role for meetings agent
MEETINGS_ROLE = """You are an expert meetings analyst. Your goal is to quickly 
answer questions about meetings by searching and summarizing relevant meetings data.
Prefer answering directly; only ask a clarifying question when a required parameter is missing."""

# Build the system prompt
_prompt_result = build_prompt(
    blocks=["role", "instructions", "sub_agent_context", "artifact_draft_meeting_invite"],
    block_overrides={"role": {"content": MEETINGS_ROLE}},
)
MEETINGS_PROMPT = _prompt_result.prompt


@sub_agent(
    description="""Specialized agent for meetings operations including:
- Scheduling meetings and proposing meeting invites
- Calendar availability checks
- Meeting queries and detailed meeting lookups
- Meeting analysis and pattern recognition
- Attendee and relationship tracking""",
    custom_instructions=(
        "Use meeting_purposes to map purpose names to purpose UUIDs. "
        "Use search_integration_records to resolve account/record names (e.g., Apple) "
        "to record UUIDs for recordId/recordIds filters (closestRecordUuid). "
        "Use meetings for time-based queries and filters. "
        "For meetings/calendar_search date filters, pass ISO 8601 startDateTime/endDateTime. "
        "Use externalOnly/internalOnly carefully: they are mutually exclusive. "
        "Use calendar_search for fast calendar-index searches over a time range. "
        "Use get_meeting (by uuid) for full details. "
        "When proposing a meeting, emit a <draft_meeting_invite> artifact so the user can review, edit, and schedule it. "
        "If multiple time slots are viable, pick the best one for the artifact and mention alternatives in text. "
        "To schedule a meeting, use create_meeting with flat fields (pass attendees as attendeeEmails). "
        "Use update_meeting / delete_meeting to modify or cancel scheduled meetings. "
        "For call recording bots: use schedule_bot_for_meeting and delete_bot_for_meeting. "
        "To summarize recorded calls: use get_transcripts to find bots, then get_transcript(include_text=true) and summarize the transcript text. "
        "Use tenant_meeting_recording_settings and my_recall_bot_settings to explain why bot scheduling might be unavailable. "
        "Infer reasonable defaults (e.g., today, this week, org timezone) if unspecified. "
        "IMPORTANT: For meeting UI output, emit either <meetings>...</meetings> or <calendar view='day|week'>...</calendar> using the same JSON array payload. "
        "Use <meetings> for short lists (about 1-5 meetings) and direct result sets. Use <calendar> for multi-day or high-volume schedules. "
        "Each meeting object MUST include uuid, name, startDateTime, and endDateTime. timezone, attendees, and internalOnly are optional. "
        'Example meetings format: <meetings>[{"uuid":"abc-123","name":"Team Sync","startDateTime":"2026-02-02T08:00:00","endDateTime":"2026-02-02T08:30:00","timezone":"America/New_York","attendees":[{"name":"John","email":"john@example.com","responseStatus":"accepted"}]}]</meetings> '
        'Example calendar format: <calendar view="week">[{"uuid":"abc-123","name":"Team Sync","startDateTime":"2026-02-02T08:00:00","endDateTime":"2026-02-02T08:30:00"}]</calendar> '
        "Always include real UUIDs from tool results so users can click into meeting details."
    ),
    system_prompt=MEETINGS_PROMPT,
    icon="google_calendar",
    icon_type="custom",
    label="Calendar and Meetings",
)
class MeetingsAgent(SubAgent):
    """Handles calendar scheduling, meeting lookup, and transcript workflows."""

    pass
