from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from framework.artifacts import StateAction, artifact


class DraftMeetingAttachment(BaseModel):
    model_config = ConfigDict(extra="allow")

    file_id: str | None = Field(default=None, description="Materialized attachment id.")
    name: str | None = Field(default=None, description="Display filename.")
    art_id: str | None = Field(default=None, description="Artifact id to materialize server-side.")
    format: str | None = Field(default=None, description="Requested materialization format for art_id.")


class DraftMeetingInviteContent(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str | None = Field(default=None, description="Meeting title.")
    startDateTime: str | None = Field(default=None, description="ISO start datetime.")
    endDateTime: str | None = Field(default=None, description="ISO end datetime.")
    timezone: str | None = Field(default=None, description="IANA timezone for the invite.")
    attendees: list[str] | str | None = Field(default=None, description="Attendee emails.")
    attendeeEmails: list[str] | None = Field(default=None, description="Normalized attendee email list.")
    description: str | None = None
    attachments: list[DraftMeetingAttachment] | str | None = None


@artifact(
    artifact_type="draft_meeting_invite",
    label="Meeting Invitation",
    icon="calendar",
    actions={"scheduled": StateAction(timestamp_key="scheduled_at")},
    content_schema=DraftMeetingInviteContent,
    requires_review=True,
    review_resolves_on=["scheduled"],
    in_progress_status="Composing",
    description="A new meeting invitation the user can review, edit, and schedule. Emit <draft_meeting_invite> when proposing a brand-new meeting; load the spec for the required time and attendee fields.",
    agent=["MainAgent", "MeetingsAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Meeting Scheduler:**
    `<draft_meeting_invite><name>...</name><startDateTime>ISO</startDateTime><endDateTime>ISO</endDateTime><attendees>email1,email2</attendees><description>...</description><attachments>[{"file_id":"...","name":"..."}]</attachments></draft_meeting_invite>`
    Required: name, startDateTime, endDateTime. Optional: attendees, description, attachments.
    Preferred attachments format: `<attachments>[{"file_id":"...","name":"..."}]</attachments>`; fallback: comma-separated names.
    To attach a self-generated report, magazine, podcast episode, or cached query result, first call `save_as_file(ref="art_xxx", format="docx")` (or `"html"` / `"mp3"` / `"csv"` / `"xlsx"`) to get a `file_id`, then include `{"file_id": <returned>, "name": <returned>}` in the attachments array.
    Or use the short form `{"art_id": "art_xxx", "format": "docx"}` — the system auto-materializes it server-side.
    To revise: add `id="art_xxx"` attribute.
    Use this when proposing a *new* meeting the user can edit + save + schedule. Use `<meetings>` to list existing meetings by `uuid` (so the UI can open the live sidebar for latest details).
    """
    desc = content.get("description")
    name = content.get("name") or "Untitled meeting"
    start = content.get("startDateTime")
    return {
        "title": name,
        "subtitle": start or None,
        "name": name,
        "start": start or "?",
        "end": content.get("endDateTime"),
        "attendees": content.get("attendees"),
        "description_preview": desc[:200] if isinstance(desc, str) else None,
    }
