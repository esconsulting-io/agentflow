from typing import Any

from framework.artifacts import artifact


@artifact(
    type="draft_meeting_invite",
    label="Meeting Invitation",
    icon="calendar",
    actions={"scheduled": "scheduled_at"},
    streaming_status="Composing",
    description="A meeting invitation the user can review, edit, and schedule.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any], _type: str) -> dict[str, Any]:
    """**Meeting Scheduler:**
    `<draft_meeting_invite><name>...</name><startDateTime>ISO</startDateTime><endDateTime>ISO</endDateTime><attendees>email1,email2</attendees><description>...</description></draft_meeting_invite>`
    Required: name, startDateTime, endDateTime. Optional: attendees, description.
    To revise: add `id="art_xxx"` attribute.
    Use this when proposing a *new* meeting the user can edit + save + schedule. Use `<meetings>` to list existing meetings by `uuid` (so the UI can open the live sidebar for latest details).
    """
    desc = content.get("description")
    return {
        "name": content.get("name", "?"),
        "start": content.get("startDateTime", "?"),
        "end": content.get("endDateTime"),
        "attendees": content.get("attendees"),
        "description_preview": desc[:200] if isinstance(desc, str) else None,
    }
