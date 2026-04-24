from typing import Any

from framework.artifacts import artifact


@artifact(
    type="tasks_table",
    label="Tasks",
    icon="checklist",
    description="A live, editable view of existing tasks the user can inspect, edit, create, or delete inline.",
    default_status="Loaded",
    streaming_status="Loading",
    supports_streaming=False,
    # Events are per-event, not state transitions: each user mutation posts
    # to ``POST /artifacts/{id}/action`` with its own ``at``. Declared via
    # ``event_actions`` so the state-diff path (``_write_action_context_if_transitioned``)
    # never fires on them — even if a PATCH /state ever names one.
    event_actions={"task_created", "task_updated", "task_deleted"},
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any], _type: str) -> dict[str, Any]:
    """**Tasks Table:** `<tasks_table title="...">{"taskUuids":["uuid",...]}</tasks_table>`
    Required: taskUuids (non-empty array of existing task UUIDs). Optional: title.
    Use this to show the user a live, editable view of an existing set of tasks they care
    about — not for drafting a single new task (use `<draft_task>` for that). Each task
    renders as a row with priority, due date, assignees, and record; the user can edit
    fields, toggle completion, create new tasks, or delete inline. Their actions feed
    back as `<artifact_action>` events on the next turn so you can respond to what they did.
    To revise: add `id="art_xxx"` attribute.
    """
    raw_uuids = content.get("taskUuids", [])
    task_uuids = [u for u in raw_uuids if isinstance(u, str) and u.strip()] if isinstance(raw_uuids, list) else []
    title = content.get("title")
    return {
        "title": title if isinstance(title, str) and title.strip() else None,
        "count": len(task_uuids),
        "task_uuids": task_uuids,
    }
