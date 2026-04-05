"""
Account Summary prompt builder.

Builds system and user prompts for generating structured account summaries
via a one-shot LLM call. Ported from the Syncly API TypeScript implementation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MAX_EMAIL_BODY_LENGTH = 500
MAX_EMAILS_IN_PROMPT = 3

FIELD_LABEL_MAP: dict[str, str] = {
    "revenueKey": "Annual Revenue",
    "accountHealthKey": "Health Sentiment",
    "renewalDateKey": "Renewal Date",
    "customerStartDateKey": "Customer Since",
}

# ---------------------------------------------------------------------------
# Recommendation types
# ---------------------------------------------------------------------------

RECOMMENDATION_TYPES: dict[str, str] = {
    "get_wider": "Target more contacts within the account to expand reach",
    "get_higher": "Engage more senior or executive-level contacts",
    "increase_awareness": "Share case study, recommend webinar, demo new features or product roadmap",
    "increase_adoption": "Drive product usage and feature adoption",
    "escalate_issue": "Escalate an issue to appropriate stakeholders",
    "advocate_product_request": "Advocate internally for a product feature request from this customer",
    "schedule_qbr_ebr": "Schedule or run a Quarterly/Executive Business Review",
    "schedule_onboarding": "Schedule an onboarding session for new users or features",
    "plan_renewal": "Plan for upcoming renewal conversation",
    "other": "Custom recommendation (provide customType field)",
}

RECOMMENDATION_TYPE_VALUES = list(RECOMMENDATION_TYPES.keys())

# ---------------------------------------------------------------------------
# JSON schema for structured LLM output
# ---------------------------------------------------------------------------

ACCOUNT_SUMMARY_RESPONSE_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": "2-3 paragraph summary of engagement trends and relationship health",
        },
        "recommendations": {
            "type": "array",
            "description": "2-3 actionable recommendations",
            "minItems": 2,
            "maxItems": 3,
            "items": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Short, action-oriented name",
                    },
                    "description": {
                        "type": "string",
                        "description": "Why this matters and what to do (1-2 sentences)",
                    },
                    "type": {
                        "type": "string",
                        "enum": RECOMMENDATION_TYPE_VALUES,
                        "description": "The type of recommendation",
                    },
                    "customType": {
                        "type": "string",
                        "description": "Descriptive name when type is 'other'",
                    },
                    "proposedAction": {
                        "type": "string",
                        "description": "Specific actionable next step",
                    },
                },
                "required": ["title", "description", "type"],
            },
        },
    },
    "required": ["summary", "recommendations"],
}

# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass
class AttendeeData:
    name: str
    email: str
    title: str | None = None


@dataclass
class MeetingData:
    title: str
    date: str
    attendees: list[AttendeeData] = field(default_factory=list)
    purpose: str | None = None


@dataclass
class MeetingStats:
    count: int
    days: int


@dataclass
class EmailStats:
    sent: int
    received: int
    days: int


@dataclass
class EmailData:
    subject: str
    date: str
    direction: str  # "INBOUND" | "OUTBOUND"
    recipients: list[str] = field(default_factory=list)
    body: str | None = None


@dataclass
class SalesforceField:
    label: str
    value: str | None
    field_name: str


@dataclass
class InitiativeData:
    name: str
    is_compliant: bool
    description: str | None = None
    data_category: str | None = None
    measurement_description: str | None = None
    time_window: str | None = None
    threshold_description: str | None = None


@dataclass
class AccountSummaryData:
    account_name: str
    today_date: str = field(default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    recent_meeting: MeetingData | None = None
    next_meeting: MeetingData | None = None
    meeting_stats: MeetingStats = field(default_factory=lambda: MeetingStats(count=0, days=30))
    unique_attendee_count: int = 0
    email_stats: EmailStats = field(default_factory=lambda: EmailStats(sent=0, received=0, days=30))
    recent_emails: list[EmailData] = field(default_factory=list)
    salesforce_fields: list[SalesforceField] = field(default_factory=list)
    initiatives: list[InitiativeData] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------


def _truncate_email_body(body: str | None) -> str | None:
    if not body:
        return None
    if len(body) <= MAX_EMAIL_BODY_LENGTH:
        return body
    return body[:MAX_EMAIL_BODY_LENGTH] + "... [truncated]"


def _format_date(date_str: str) -> str:
    try:
        dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        return dt.strftime("%b %d, %Y")
    except (ValueError, AttributeError):
        return date_str


def _format_currency(value: str) -> str:
    try:
        num = float(value)
        if num >= 1_000_000:
            return f"${num / 1_000_000:,.1f}M"
        if num >= 1_000:
            return f"${num:,.0f}"
        return f"${num:,.2f}"
    except (ValueError, TypeError):
        return value


def _format_field_value(label: str, value: str | None) -> str:
    if value is None or value == "":
        return "Not set"
    lower = label.lower()
    if any(kw in lower for kw in ("date", "created", "renewal", "since")):
        return _format_date(value)
    if any(kw in lower for kw in ("revenue", "arr", "mrr", "amount")):
        return _format_currency(value)
    return value


def _format_attendee(attendee: AttendeeData) -> str:
    if attendee.title:
        return f"{attendee.name} ({attendee.title})"
    return attendee.name


def _format_attendee_list(attendees: list[AttendeeData], max_display: int = 8) -> str:
    if not attendees:
        return "None"
    displayed = attendees[:max_display]
    remaining = len(attendees) - max_display
    formatted = ", ".join(_format_attendee(a) for a in displayed)
    if remaining > 0:
        return f"{formatted} (+{remaining} more)"
    return formatted


# ---------------------------------------------------------------------------
# Prompt builders
# ---------------------------------------------------------------------------


def _build_recommendation_type_guide() -> str:
    return "\n".join(f'  - "{k}": {v}' for k, v in RECOMMENDATION_TYPES.items())


def build_system_prompt() -> str:
    """Build the system prompt for account summary generation."""
    return f"""You are a customer success manager giving a quick account briefing to a colleague.

Guidelines:
- Be concise and direct (2-3 short paragraphs max for the summary)
- Focus on engagement trends and relationship health
- Highlight anything notable (positive or concerning)
- Provide 2-3 specific, actionable recommendations
- Use a professional but friendly tone
- Do not make up information not provided in the data

Writing style:
- Write naturally, as you would in a conversation with a colleague
- Avoid technical jargon, system terminology, or internal configuration details
- Never use terms like "compliant", "non-compliant", "threshold", "aggregation", or reference specific metric values
- Frame recommendations around customer outcomes and relationship building, not system metrics
- When discussing priorities/initiatives, describe what needs to happen in plain business terms

Response Format:
You must respond with a JSON object containing:
- "summary": A brief 2-3 paragraph summary of the account's current status and engagement
- "recommendations": An array of 2-3 actionable recommendations

Each recommendation must include:
- "title": A short, action-oriented name (e.g., "Schedule Executive Check-in")
- "description": Why this matters and what to do (1-2 sentences)
- "type": One of the following recommendation types:
{_build_recommendation_type_guide()}
- "customType": (only required if type is "other") A descriptive name for the custom action
- "proposedAction": (optional) A specific next step to take (e.g., "Send calendar invite for next Tuesday")

Choose the most appropriate recommendation type from the list. Use "other" \
only when none of the predefined types fit."""


def build_user_prompt(data: AccountSummaryData) -> str:
    """Build the user prompt from gathered account data."""
    sections: list[str] = []

    # Header
    sections.append(f"Account: {data.account_name}")
    sections.append(f"Report Date: {data.today_date}")
    sections.append("")

    # Salesforce fields
    if data.salesforce_fields:
        sections.append("## Account Details (from Salesforce)")
        for sf in data.salesforce_fields:
            sections.append(f"- {sf.label}: {_format_field_value(sf.label, sf.value)}")
        sections.append("")

    # Meeting activity
    sections.append("## Meeting Activity")
    sections.append(f"- Meetings in past {data.meeting_stats.days} days: {data.meeting_stats.count}")
    sections.append(f"- Unique attendees in past {data.meeting_stats.days} days: {data.unique_attendee_count}")

    if data.recent_meeting:
        sections.append("")
        sections.append("Most Recent Meeting:")
        sections.append(f"- Title: {data.recent_meeting.title}")
        sections.append(f"- Date: {_format_date(data.recent_meeting.date)}")
        if data.recent_meeting.purpose:
            sections.append(f"- Purpose: {data.recent_meeting.purpose}")
        if data.recent_meeting.attendees:
            sections.append(f"- Attendees: {_format_attendee_list(data.recent_meeting.attendees)}")
    else:
        sections.append("")
        sections.append("Most Recent Meeting: No recent meetings found")

    if data.next_meeting:
        sections.append("")
        sections.append("Next Scheduled Meeting:")
        sections.append(f"- Title: {data.next_meeting.title}")
        sections.append(f"- Date: {_format_date(data.next_meeting.date)}")
        if data.next_meeting.purpose:
            sections.append(f"- Purpose: {data.next_meeting.purpose}")
        if data.next_meeting.attendees:
            sections.append(f"- Attendees: {_format_attendee_list(data.next_meeting.attendees)}")
    else:
        sections.append("")
        sections.append("Next Scheduled Meeting: No upcoming meetings scheduled")
    sections.append("")

    # Email activity
    sections.append("## Email Activity")
    sections.append(f"- Emails sent (past {data.email_stats.days} days): {data.email_stats.sent}")
    sections.append(f"- Emails received (past {data.email_stats.days} days): {data.email_stats.received}")

    if data.recent_emails:
        sections.append("")
        sections.append("Recent Emails:")
        for email in data.recent_emails[:MAX_EMAILS_IN_PROMPT]:
            direction_label = "Sent" if email.direction == "OUTBOUND" else "Received"
            sections.append(f"\n### [{direction_label}] {email.subject}")
            sections.append(f"Date: {_format_date(email.date)}")
            truncated = _truncate_email_body(email.body)
            if truncated:
                sections.append(f"Content: {truncated}")
    sections.append("")

    # Initiatives
    if data.initiatives:
        sections.append("## Key Priorities")
        sections.append("")
        sections.append("These are the initiatives your organization is tracking for this account:")
        sections.append("")
        for i, init in enumerate(data.initiatives, 1):
            status = "On track" if init.is_compliant else "Needs attention"
            sections.append(f"{i}. **{init.name}**: {status}")
            if init.description:
                sections.append(f"   {init.description}")
            if init.measurement_description:
                sections.append(f"   What it measures: {init.measurement_description}")
            if init.threshold_description and init.time_window:
                sections.append(f"   Target: {init.threshold_description} within {init.time_window}")
            elif init.threshold_description:
                sections.append(f"   Target: {init.threshold_description}")
            elif init.time_window:
                sections.append(f"   Timeframe: {init.time_window}")
            if init.data_category and not init.measurement_description:
                sections.append(f"   Data source: {init.data_category}")
            sections.append("")

    # Closing instructions
    sections.append("---")
    sections.append("")
    sections.append("Based on the above data, provide your analysis and recommendations.")

    needs_attention = [i for i in data.initiatives if not i.is_compliant]
    if needs_attention:
        sections.append("")
        sections.append(
            "Note: Focus your recommendations on addressing the priorities marked "
            '"Needs attention" above. Suggest concrete actions that would help move these forward.'
        )
    elif data.initiatives:
        sections.append("")
        sections.append(
            "Note: All priorities are currently on track. Focus recommendations "
            "on maintaining momentum and deepening the relationship."
        )

    return "\n".join(sections)
