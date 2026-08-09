from typing import Any

from artifacts.draft_meeting_invite.schema import DraftMeetingInviteContent
from framework.artifacts import ArtifactBackendActionRoute, StateAction, ToolAction, artifact


@artifact(
    artifact_type="draft_meeting_invite",
    label="Meeting Invitation",
    icon="calendar",
    actions={"scheduled": StateAction(timestamp_key="scheduled_at")},
    backend_actions=("schedule",),
    backend_action_routes={
        "schedule": ArtifactBackendActionRoute(method="POST", path="/artifacts/{artifact_id}/schedule-meeting")
    },
    tool_actions={
        "schedule": ToolAction(
            tool_names=("create_meeting",),
            completed_state="scheduled",
            in_progress_state="scheduling",
            discarded_state=None,
            lease_timeout_seconds=900,
        )
    },
    content_schema=DraftMeetingInviteContent,
    requires_review=True,
    review_resolves_on=["scheduled"],
    in_progress_status="Composing",
    description="A new meeting invitation the user can review, edit, and schedule. Emit <draft_meeting_invite> when proposing a brand-new meeting; load the spec for the required time and attendee fields.",
    agent=["MainAgent", "MeetingsAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Meeting Scheduler:**
    `<draft_meeting_invite><name>...</name><startDateTime>ISO</startDateTime><endDateTime>ISO</endDateTime><attendeeEmails>["email1","email2"]</attendeeEmails><description>...</description><attachments>[{"file_id":"...","name":"..."}]</attachments></draft_meeting_invite>`
    Required: name, startDateTime, endDateTime. Optional: attendeeEmails, description, attachments.
    Attachments format: `<attachments>[{"file_id":"...","name":"..."}]</attachments>`.
    To attach a self-generated report, magazine, or cached query result, first call `save_as_file(ref="art_xxx", format=...)` — the artifact's system-event hint names its valid formats — to get a `file_id`, then include `{"file_id": <returned>, "name": <returned>}` in the attachments array.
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
        "attendeeEmails": content.get("attendeeEmails"),
        "description_preview": desc[:200] if isinstance(desc, str) else None,
    }
