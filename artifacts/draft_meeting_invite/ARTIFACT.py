from typing import Any

from framework.artifacts import StateAction, artifact


@artifact(
    artifact_type="draft_meeting_invite",
    label="Meeting Invitation",
    icon="calendar",
    actions={"scheduled": StateAction(timestamp_key="scheduled_at")},
    requires_review=True,
    review_resolves_on=["scheduled"],
    in_progress_status="Composing",
    description="A meeting invitation the user can review, edit, and schedule.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Meeting Scheduler:**
    `<draft_meeting_invite><name>...</name><startDateTime>ISO</startDateTime><endDateTime>ISO</endDateTime><attendees>email1,email2</attendees><description>...</description></draft_meeting_invite>`
    Required: name, startDateTime, endDateTime. Optional: attendees, description.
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
