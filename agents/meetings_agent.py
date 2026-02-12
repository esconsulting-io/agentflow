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
        "IMPORTANT: When listing meetings, you MUST emit a <meetings> tag containing a JSON array with the meeting data from your tool results. "
        "Include uuid, name, startDateTime, endDateTime, timezone, and attendees for each meeting. "
        'Example format: <meetings>[{"uuid":"abc-123","name":"Team Sync","startDateTime":"2026-02-02T08:00:00","endDateTime":"2026-02-02T08:30:00","timezone":"America/New_York","attendees":[{"name":"John","email":"john@example.com","responseStatus":"accepted"}]}]</meetings> '
        "This enables users to click on meetings to see full details. Always include the <meetings> tag with real UUIDs from the tool results."
    ),
    system_prompt=MEETINGS_PROMPT,
    icon="google_calendar",
    icon_type="custom",
)
class MeetingsAgent(SubAgent):
    pass
